"""Order-processing environment: real sqlite-backed tools for the
"Order processing" flowchart (export prefix Order_processing).

The database holds customers, products, credit cards, orders, payments and
shipments. Routing outcomes come from the data: stock levels decide
In stock / Out of stock, the card's valid flag decides Valid / Invalid.

The task input only names the order id — everything else (sku, card token,
amount) must be taken from tool results, which is exactly how a real agent
would work an order queue.
"""
from environment import EnvError

EXPORT = 'Order_processing'

SCHEMA = """
CREATE TABLE customers (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  email TEXT NOT NULL,
  street TEXT NOT NULL,
  city TEXT NOT NULL
);
CREATE TABLE products (
  sku TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  price REAL NOT NULL,
  stock INTEGER NOT NULL
);
CREATE TABLE cards (
  token TEXT PRIMARY KEY,
  customer_id INTEGER NOT NULL REFERENCES customers(id),
  brand TEXT NOT NULL,
  last4 TEXT NOT NULL,
  valid INTEGER NOT NULL
);
CREATE TABLE orders (
  id TEXT PRIMARY KEY,
  customer_id INTEGER NOT NULL REFERENCES customers(id),
  sku TEXT NOT NULL REFERENCES products(sku),
  qty INTEGER NOT NULL,
  card_token TEXT NOT NULL REFERENCES cards(token),
  amount REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  cancel_reason TEXT
);
CREATE TABLE payments (
  id INTEGER PRIMARY KEY,
  order_id TEXT NOT NULL REFERENCES orders(id),
  card_token TEXT NOT NULL,
  amount REAL NOT NULL,
  status TEXT NOT NULL
);
CREATE TABLE shipments (
  id INTEGER PRIMARY KEY,
  order_id TEXT NOT NULL REFERENCES orders(id),
  address TEXT NOT NULL,
  tracking TEXT NOT NULL,
  status TEXT NOT NULL
);
"""

FIRST = ['Ava', 'Liam', 'Noah', 'Emma', 'Mia', 'Ethan', 'Sofia', 'Lucas', 'Olivia', 'Mason']
LAST = ['Johnson', 'Garcia', 'Chen', 'Patel', 'Kim', 'Novak', 'Rossi', 'Silva', 'Weber', 'Dubois']
STREETS = ['Oak Ave', 'Maple St', 'Cedar Rd', 'Elm Blvd', 'Pine Ln']
CITIES = ['Austin', 'Berlin', 'Lyon', 'Osaka', 'Toronto', 'Izmir']
BRANDS = ['visa', 'mastercard', 'amex']
PRODUCTS = [
    ('USBC-CABLE-2M', 'USB-C Cable 2m', 9.99),
    ('HDMI-CABLE-1M', 'HDMI Cable 1m', 7.49),
    ('MOUSE-WL-BLK', 'Wireless Mouse Black', 24.90),
    ('KB-MECH-87', 'Mechanical Keyboard 87-key', 89.00),
    ('SSD-NVME-1TB', 'NVMe SSD 1TB', 104.50),
    ('HUB-USB3-4P', 'USB 3.0 Hub 4-port', 19.99),
    ('MON-27-4K', '27-inch 4K Monitor', 329.00),
    ('CAM-WEB-1080', 'Webcam 1080p', 39.90),
    ('CHG-GAN-65W', 'GaN Charger 65W', 45.00),
    ('DOCK-TB4', 'Thunderbolt 4 Dock', 219.00),
]


def seed(db, rng):
    for i in range(8):
        name = f'{rng.choice(FIRST)} {rng.choice(LAST)}'
        email = name.lower().replace(' ', '.') + '@example.com'
        street = f'{rng.randint(1, 400)} {rng.choice(STREETS)}'
        db.execute('INSERT INTO customers (id, name, email, street, city) VALUES (?,?,?,?,?)',
                   (i + 1, name, email, street, rng.choice(CITIES)))
        for _ in range(rng.randint(1, 2)):
            token = f'tok_{rng.randrange(16**10):010x}'
            db.execute('INSERT INTO cards (token, customer_id, brand, last4, valid) VALUES (?,?,?,?,?)',
                       (token, i + 1, rng.choice(BRANDS), f'{rng.randint(0, 9999):04d}',
                        1 if rng.random() < 0.8 else 0))
    for sku, pname, price in PRODUCTS:
        db.execute('INSERT INTO products (sku, name, price, stock) VALUES (?,?,?,?)',
                   (sku, pname, price, rng.choice([0, rng.randint(1, 30), rng.randint(1, 30)])))
    # some completed history so the pending order is not the only row around
    for k in range(6):
        cust = db.execute('SELECT id FROM customers').fetchall()[rng.randrange(8)]['id']
        card = db.execute('SELECT token FROM cards WHERE customer_id=?', (cust,)).fetchone()['token']
        sku, _, price = rng.choice(PRODUCTS)
        qty = rng.randint(1, 3)
        db.execute('INSERT INTO orders (id, customer_id, sku, qty, card_token, amount, status) '
                   'VALUES (?,?,?,?,?,?,?)',
                   (f'ORD-{1000 + k}', cust, sku, qty, card, round(price * qty, 2),
                    rng.choice(['shipped', 'cancelled', 'shipped'])))


# ---------- tool handlers ----------

def _order(db, order_id):
    row = db.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
    if row is None:
        raise EnvError(f"order '{order_id}' not found")
    return row


def receive_order(db, args):
    o = _order(db, args['order_id'])
    if o['status'] != 'pending':
        raise EnvError(f"order '{o['id']}' is not pending (status: {o['status']})")
    db.execute("UPDATE orders SET status='received' WHERE id=?", (o['id'],))
    cust = db.execute('SELECT name, city FROM customers WHERE id=?', (o['customer_id'],)).fetchone()
    prod = db.execute('SELECT name FROM products WHERE sku=?', (o['sku'],)).fetchone()
    return {'status': 'ok', 'order': {
        'order_id': o['id'], 'customer': cust['name'], 'city': cust['city'],
        'sku': o['sku'], 'product': prod['name'], 'qty': o['qty'],
        'amount': o['amount'], 'card_token': o['card_token'],
    }}


def check_stock(db, args):
    p = db.execute('SELECT * FROM products WHERE sku=?', (args['sku'],)).fetchone()
    if p is None:
        raise EnvError(f"unknown sku '{args['sku']}'")
    o = db.execute("SELECT qty FROM orders WHERE sku=? AND status='received' "
                   'ORDER BY rowid DESC LIMIT 1', (args['sku'],)).fetchone()
    requested = o['qty'] if o else 1
    in_stock = p['stock'] >= requested
    return {'status': 'ok', 'sku': p['sku'], 'available': p['stock'], 'requested': requested,
            'outcome': 'In stock' if in_stock else 'Out of stock'}


def check_credit_card(db, args):
    c = db.execute('SELECT * FROM cards WHERE token=?', (args['card_token'],)).fetchone()
    if c is None:
        raise EnvError(f"unknown card token '{args['card_token']}'")
    return {'status': 'ok', 'brand': c['brand'], 'last4': c['last4'],
            'outcome': 'Valid' if c['valid'] else 'Invalid'}


def process_credit_card(db, args):
    c = db.execute('SELECT * FROM cards WHERE token=?', (args['card_token'],)).fetchone()
    if c is None:
        raise EnvError(f"unknown card token '{args['card_token']}'")
    if not c['valid']:
        raise EnvError('card declined: token is invalid')
    o = db.execute("SELECT * FROM orders WHERE card_token=? AND status='received' "
                   'ORDER BY rowid DESC LIMIT 1', (args['card_token'],)).fetchone()
    if o is None:
        raise EnvError('no received order is awaiting payment on this card')
    amount = round(float(args['amount']), 2)
    if amount != o['amount']:
        raise EnvError(f'amount mismatch: order {o["id"]} totals {o["amount"]}, got {amount}')
    db.execute('INSERT INTO payments (order_id, card_token, amount, status) VALUES (?,?,?,?)',
               (o['id'], c['token'], amount, 'captured'))
    db.execute('UPDATE products SET stock = stock - ? WHERE sku=?', (o['qty'], o['sku']))
    db.execute("UPDATE orders SET status='paid' WHERE id=?", (o['id'],))
    pay_id = db.execute('SELECT MAX(id) FROM payments').fetchone()[0]
    return {'status': 'ok', 'payment_id': pay_id, 'charged': amount, 'currency': 'USD'}


def deliver_order(db, args):
    o = _order(db, args['order_id'])
    if o['status'] != 'paid':
        raise EnvError(f"order '{o['id']}' cannot ship: status is '{o['status']}', payment required first")
    cust = db.execute('SELECT * FROM customers WHERE id=?', (o['customer_id'],)).fetchone()
    n = db.execute('SELECT COUNT(*) FROM shipments').fetchone()[0]
    tracking = f'TRK-{50001 + n}'
    db.execute('INSERT INTO shipments (order_id, address, tracking, status) VALUES (?,?,?,?)',
               (o['id'], f"{cust['street']}, {cust['city']}", tracking, 'in_transit'))
    db.execute("UPDATE orders SET status='shipped' WHERE id=?", (o['id'],))
    return {'status': 'ok', 'tracking': tracking, 'address': f"{cust['street']}, {cust['city']}"}


def cancel_order(db, args):
    o = _order(db, args['order_id'])
    if o['status'] in ('shipped', 'cancelled'):
        raise EnvError(f"order '{o['id']}' cannot be cancelled (status: {o['status']})")
    db.execute("UPDATE orders SET status='cancelled', cancel_reason=? WHERE id=?",
               (args['reason'], o['id']))
    return {'status': 'ok', 'order_id': o['id'], 'cancelled': True}


HANDLERS = {
    'receive_order': receive_order,
    'check_stock': check_stock,
    'check_credit_card': check_credit_card,
    'process_credit_card': process_credit_card,
    'deliver_order': deliver_order,
    'cancel_order': cancel_order,
}


# ---------- scenarios ----------

def _place_order(db, rng, in_stock, card_valid):
    """Create the pending order this episode is about, forcing the data
    conditions that route the workflow down the target path."""
    cust = rng.choice(db.execute('SELECT id FROM customers').fetchall())['id']
    card = rng.choice(db.execute('SELECT token FROM cards WHERE customer_id=?', (cust,)).fetchall())['token']
    sku, _, price = rng.choice(PRODUCTS)
    qty = rng.randint(1, 3)
    db.execute('UPDATE products SET stock=? WHERE sku=?',
               (qty + rng.randint(2, 20) if in_stock else rng.randint(0, qty - 1), sku))
    db.execute('UPDATE cards SET valid=? WHERE token=?', (1 if card_valid else 0, card))
    n = db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]
    order_id = f'ORD-{2000 + n}'
    db.execute('INSERT INTO orders (id, customer_id, sku, qty, card_token, amount) VALUES (?,?,?,?,?,?)',
               (order_id, cust, sku, qty, card, round(price * qty, 2)))
    return order_id


def _final(db, order_id, status, payments, shipments):
    o = db.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
    npay = db.execute('SELECT COUNT(*) FROM payments WHERE order_id=?', (order_id,)).fetchone()[0]
    nship = db.execute('SELECT COUNT(*) FROM shipments WHERE order_id=?', (order_id,)).fetchone()[0]
    if o['status'] != status:
        return f"order status is '{o['status']}', expected '{status}'"
    if npay != payments:
        return f'expected {payments} payment(s), found {npay}'
    if nship != shipments:
        return f'expected {shipments} shipment(s), found {nship}'
    return None


def _scenario(name, path, in_stock, card_valid, status, payments, shipments):
    state = {}

    def setup(db, rng):
        state['order_id'] = _place_order(db, rng, in_stock, card_valid)
        return (f"A new customer order has arrived with order id {state['order_id']}. "
                'Process it according to the workflow.')

    def check(db):
        return _final(db, state['order_id'], status, payments, shipments)

    return {'name': name, 'path': path, 'setup': setup, 'check': check}


SCENARIOS = [
    _scenario('happy-path', 2, in_stock=True, card_valid=True,
              status='shipped', payments=1, shipments=1),
    _scenario('out-of-stock', 1, in_stock=False, card_valid=True,
              status='cancelled', payments=0, shipments=0),
    _scenario('invalid-card', 3, in_stock=True, card_valid=False,
              status='cancelled', payments=0, shipments=0),
]
