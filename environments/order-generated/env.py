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


# === scenarios generated by scenario_designer ===
def _setup_out_of_stock(db, rng):
    # Insert a customer
    db.execute(
        'INSERT INTO customers (id, name, email, street, city) VALUES (?,?,?,?,?)',
        (100, 'Test User', 'test.user@example.com', '123 Oak Ave', 'Austin')
    )
    # Insert a card (valid, doesn't matter for this path)
    db.execute(
        'INSERT INTO cards (token, customer_id, brand, last4, valid) VALUES (?,?,?,?,?)',
        ('tok_card_p1', 100, 'visa', '1234', 1)
    )
    # Insert a product with stock=0 (out of stock)
    db.execute(
        'INSERT INTO products (sku, name, price, stock) VALUES (?,?,?,?)',
        ('SKU-NO-STOCK', 'Empty Product', 9.99, 0)
    )
    # Insert a pending order for this product with qty=1
    db.execute(
        'INSERT INTO orders (id, customer_id, sku, qty, card_token, amount, status) VALUES (?,?,?,?,?,?,?)',
        ('ORD-P1-001', 100, 'SKU-NO-STOCK', 1, 'tok_card_p1', 9.99, 'pending')
    )
    return 'Process pending order ORD-P1-001.'


def check(db):
    row = db.execute("SELECT status, cancel_reason FROM orders WHERE id='ORD-P1-001'").fetchone()
    if row is None:
        return 'Order ORD-P1-001 not found'
    if row['status'] != 'cancelled':
        return f"Expected order status 'cancelled', got '{row['status']}'"
    if row['cancel_reason'] is None:
        return 'cancel_reason is NULL'
    return None

def _check_out_of_stock(db):
    row = db.execute("SELECT status, cancel_reason FROM orders WHERE id='ORD-P1-001'").fetchone()
    if row is None:
        return 'Order ORD-P1-001 not found'
    if row['status'] != 'cancelled':
        return f"Expected order status 'cancelled', got '{row['status']}'"
    if row['cancel_reason'] is None:
        return 'cancel_reason is NULL'
    return None

def _setup_in_stock_valid(db, rng):
    # Insert a customer
    db.execute(
        'INSERT INTO customers (id, name, email, street, city) VALUES (?,?,?,?,?)',
        (200, 'Good Customer', 'good.customer@example.com', '456 Maple St', 'Berlin')
    )
    # Insert a valid card
    db.execute(
        'INSERT INTO cards (token, customer_id, brand, last4, valid) VALUES (?,?,?,?,?)',
        ('tok_card_valid', 200, 'visa', '5678', 1)
    )
    # Insert a product with stock=10 (in stock)
    db.execute(
        'INSERT INTO products (sku, name, price, stock) VALUES (?,?,?,?)',
        ('SKU-INSTOCK', 'In Stock Product', 25.00, 10)
    )
    # Insert a pending order with qty=1, amount=25.00
    db.execute(
        'INSERT INTO orders (id, customer_id, sku, qty, card_token, amount, status) VALUES (?,?,?,?,?,?,?)',
        ('ORD-P2-001', 200, 'SKU-INSTOCK', 1, 'tok_card_valid', 25.00, 'pending')
    )
    return 'Process pending order ORD-P2-001 through to delivery.'


def check(db):
    order = db.execute("SELECT status FROM orders WHERE id='ORD-P2-001'").fetchone()
    if order is None:
        return 'Order ORD-P2-001 not found'
    if order['status'] != 'shipped':
        return f"Expected order status 'shipped', got '{order['status']}'"
    payment = db.execute("SELECT status FROM payments WHERE order_id='ORD-P2-001'").fetchone()
    if payment is None:
        return 'No payment row for ORD-P2-001'
    if payment['status'] != 'captured':
        return f"Expected payment status 'captured', got '{payment['status']}'"
    shipment = db.execute("SELECT status FROM shipments WHERE order_id='ORD-P2-001'").fetchone()
    if shipment is None:
        return 'No shipment row for ORD-P2-001'
    if shipment['status'] != 'in_transit':
        return f"Expected shipment status 'in_transit', got '{shipment['status']}'"
    product = db.execute("SELECT stock FROM products WHERE sku='SKU-INSTOCK'").fetchone()
    if product['stock'] != 9:
        return f"Expected product stock 9, got {product['stock']}"
    return None

def _check_in_stock_valid(db):
    order = db.execute("SELECT status FROM orders WHERE id='ORD-P2-001'").fetchone()
    if order is None:
        return 'Order ORD-P2-001 not found'
    if order['status'] != 'shipped':
        return f"Expected order status 'shipped', got '{order['status']}'"
    payment = db.execute("SELECT status FROM payments WHERE order_id='ORD-P2-001'").fetchone()
    if payment is None:
        return 'No payment row for ORD-P2-001'
    if payment['status'] != 'captured':
        return f"Expected payment status 'captured', got '{payment['status']}'"
    shipment = db.execute("SELECT status FROM shipments WHERE order_id='ORD-P2-001'").fetchone()
    if shipment is None:
        return 'No shipment row for ORD-P2-001'
    if shipment['status'] != 'in_transit':
        return f"Expected shipment status 'in_transit', got '{shipment['status']}'"
    product = db.execute("SELECT stock FROM products WHERE sku='SKU-INSTOCK'").fetchone()
    if product['stock'] != 9:
        return f"Expected product stock 9, got {product['stock']}"
    return None

def _setup_in_stock_invalid_card(db, rng):
    # Insert a customer
    db.execute(
        'INSERT INTO customers (id, name, email, street, city) VALUES (?,?,?,?,?)',
        (300, 'Bad Card Holder', 'bad.card@example.com', '789 Cedar Rd', 'Lyon')
    )
    # Insert an invalid card
    db.execute(
        'INSERT INTO cards (token, customer_id, brand, last4, valid) VALUES (?,?,?,?,?)',
        ('tok_card_invalid', 300, 'mastercard', '9012', 0)
    )
    # Insert a product with stock=10 (in stock)
    db.execute(
        'INSERT INTO products (sku, name, price, stock) VALUES (?,?,?,?)',
        ('SKU-INSTOCK2', 'Valid Stock Product', 25.00, 10)
    )
    # Insert a pending order with qty=1
    db.execute(
        'INSERT INTO orders (id, customer_id, sku, qty, card_token, amount, status) VALUES (?,?,?,?,?,?,?)',
        ('ORD-P3-001', 300, 'SKU-INSTOCK2', 1, 'tok_card_invalid', 25.00, 'pending')
    )
    return 'Process pending order ORD-P3-001.'


def check(db):
    order = db.execute("SELECT status, cancel_reason FROM orders WHERE id='ORD-P3-001'").fetchone()
    if order is None:
        return 'Order ORD-P3-001 not found'
    if order['status'] != 'cancelled':
        return f"Expected order status 'cancelled', got '{order['status']}'"
    if order['cancel_reason'] is None:
        return 'cancel_reason is NULL'
    return None

def _check_in_stock_invalid_card(db):
    order = db.execute("SELECT status, cancel_reason FROM orders WHERE id='ORD-P3-001'").fetchone()
    if order is None:
        return 'Order ORD-P3-001 not found'
    if order['status'] != 'cancelled':
        return f"Expected order status 'cancelled', got '{order['status']}'"
    if order['cancel_reason'] is None:
        return 'cancel_reason is NULL'
    return None


SCENARIOS = [
    {'name': 'out-of-stock', 'path': 1, 'setup': _setup_out_of_stock, 'check': _check_out_of_stock},
    {'name': 'in-stock-valid', 'path': 2, 'setup': _setup_in_stock_valid, 'check': _check_in_stock_valid},
    {'name': 'in-stock-invalid-card', 'path': 3, 'setup': _setup_in_stock_invalid_card, 'check': _check_in_stock_invalid_card},
]
