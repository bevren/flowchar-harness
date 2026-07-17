"""Desktop trace viewer for the flowchart agent loop (tkinter, stdlib only).

Follows the newest traces/*.jsonl file in real time and renders each event:
model reasoning (when present), assistant text, tool calls with arguments,
steered tool results, and the per-episode VALID/INVALID verdict.

Usage:
    python agent/trace_viewer.py                 # follow the newest trace, live
    python agent/trace_viewer.py traces/x.jsonl  # open a specific trace
"""
import argparse
import json
import sys
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

TRACES_DIR = Path(__file__).resolve().parent.parent / 'traces'
FOLLOW = '● follow newest'

BG = '#14161d'
FG = '#e6e8ee'
DIM = '#8a90a0'
MONO = ('Consolas', 10)
UI = ('Segoe UI', 10)


class Viewer:
    def __init__(self, root, initial_file=None):
        self.root = root
        self.selected = initial_file  # None = follow newest
        self.file = None
        self.offset = 0
        self.buf = ''
        self.known_files = []
        self.images = []  # keep PhotoImage refs alive
        self.last_event_at = 0

        root.title('flowy · agent trace viewer')
        root.geometry('1050x850+60+60')
        root.configure(bg=BG)

        bar = tk.Frame(root, bg='#1b1e28')
        bar.pack(fill='x')
        tk.Label(bar, text='Trace:', bg='#1b1e28', fg=DIM, font=UI).pack(side='left', padx=(10, 4), pady=6)
        self.file_box = ttk.Combobox(bar, state='readonly', width=52, font=UI)
        self.file_box.pack(side='left', pady=6)
        self.file_box.bind('<<ComboboxSelected>>', self.on_pick)
        self.autoscroll = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text='auto-scroll', variable=self.autoscroll, bg='#1b1e28', fg=FG,
                       selectcolor='#1b1e28', activebackground='#1b1e28', activeforeground=FG,
                       font=UI).pack(side='left', padx=12)
        self.status = tk.Label(bar, text='waiting for a trace…', bg='#1b1e28', fg=DIM, font=UI)
        self.status.pack(side='right', padx=10)

        wrap = tk.Frame(root, bg=BG)
        wrap.pack(fill='both', expand=True)
        self.text = tk.Text(wrap, bg=BG, fg=FG, wrap='word', bd=0, padx=14, pady=10,
                            font=UI, insertbackground=FG, state='disabled')
        sb = ttk.Scrollbar(wrap, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y')
        self.text.pack(side='left', fill='both', expand=True)

        t = self.text
        t.tag_configure('ts', foreground='#565c6b', font=('Consolas', 8))
        t.tag_configure('run', foreground='#9db4ff', font=('Segoe UI', 12, 'bold'), spacing1=14, spacing3=2)
        t.tag_configure('runmeta', foreground=DIM, font=UI)
        t.tag_configure('episode', foreground='#e6e8ee', background='#232735',
                        font=('Segoe UI', 10, 'bold'), spacing1=12, spacing3=2)
        t.tag_configure('expected', foreground=DIM, font=MONO)
        t.tag_configure('role', foreground='#7c86ff', font=('Segoe UI', 9, 'bold'), spacing1=8)
        t.tag_configure('reason_h', foreground='#b8a44a', font=('Segoe UI', 9, 'bold'), spacing1=6)
        t.tag_configure('reason', foreground='#a9a06a', font=('Segoe UI', 10, 'italic'),
                        lmargin1=24, lmargin2=24)
        t.tag_configure('content', foreground=FG, font=UI, lmargin1=24, lmargin2=24)
        t.tag_configure('toolcall', foreground='#c9a0ff', font=MONO, lmargin1=24, lmargin2=40, spacing1=3)
        t.tag_configure('endtask', foreground='#6fc3d8', font=MONO, lmargin1=24, lmargin2=40, spacing1=3)
        t.tag_configure('result_ok', foreground='#7dcf8a', font=MONO, lmargin1=40, lmargin2=56)
        t.tag_configure('result_err', foreground='#ff8080', font=MONO, lmargin1=40, lmargin2=56)
        t.tag_configure('valid', foreground='#0d331a', background='#7dcf8a',
                        font=('Segoe UI', 10, 'bold'), spacing1=10, spacing3=10)
        t.tag_configure('invalid', foreground='#3d0d0d', background='#ff8080',
                        font=('Segoe UI', 10, 'bold'), spacing1=10, spacing3=10)
        t.tag_configure('note', foreground='#e0b050', font=UI, spacing1=4)
        t.tag_configure('errline', foreground='#ff8080', font=UI, spacing1=4)
        t.tag_configure('done', foreground=DIM, font=('Segoe UI', 10, 'bold'), spacing1=12)

        self.poll()
        self.tick_status()

    # ---------- file following ----------
    def list_traces(self):
        try:
            return sorted((f.name for f in TRACES_DIR.glob('*.jsonl')), reverse=True)
        except OSError:
            return []

    def on_pick(self, _ev):
        v = self.file_box.get()
        self.selected = None if v == FOLLOW else v

    def poll(self):
        files = self.list_traces()
        if files != self.known_files:
            self.known_files = files
            self.file_box['values'] = [FOLLOW] + files
            if not self.file_box.get():
                self.file_box.set(FOLLOW)
        target = self.selected or (files[0] if files else None)
        if target and target != self.file:
            self.file = target
            self.offset = 0
            self.buf = ''
            self.clear()
        if self.file:
            self.read_new()
        self.root.after(300, self.poll)

    def read_new(self):
        path = TRACES_DIR / self.file
        try:
            size = path.stat().st_size
            if size <= self.offset:
                return
            with path.open('rb') as f:
                f.seek(self.offset)
                chunk = f.read()
            self.offset = size
        except OSError:
            return
        self.buf += chunk.decode('utf-8', errors='replace')
        lines = self.buf.split('\n')
        self.buf = lines.pop()
        events = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        if events:
            self.last_event_at = time.time()
            self.text.configure(state='normal')
            for e in events:
                self.render(e)
            self.text.configure(state='disabled')
            if self.autoscroll.get():
                self.text.see('end')

    def tick_status(self):
        if not self.file:
            self.status.configure(text='waiting for a trace…', fg=DIM)
        elif time.time() - self.last_event_at < 3:
            self.status.configure(text=f'● LIVE · {self.file}', fg='#7dcf8a')
        else:
            self.status.configure(text=self.file, fg=DIM)
        self.root.after(1000, self.tick_status)

    def clear(self):
        self.text.configure(state='normal')
        self.text.delete('1.0', 'end')
        self.text.configure(state='disabled')
        self.images.clear()

    # ---------- rendering ----------
    def put(self, s, tag):
        self.text.insert('end', s + '\n', tag)

    @staticmethod
    def pretty(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                return value
        return json.dumps(value, ensure_ascii=False)

    def render(self, e):
        t = e.get('type')
        ts = e.get('ts', '')
        if t == 'run_start':
            self.put(f'▶ {e.get("flowchart")}', 'run')
            self.put(f'   model {e.get("model")} · export {e.get("export")} · '
                     f'{e.get("paths")} path(s) × {e.get("runs")} run(s)', 'runmeta')
            img_path = e.get('image')
            if img_path and Path(img_path).exists():
                try:
                    img = tk.PhotoImage(file=img_path)
                    factor = max(1, -(-img.width() // 460))  # ceil division
                    img = img.subsample(factor, factor)
                    self.images.append(img)
                    self.text.image_create('end', image=img, padx=10, pady=6)
                    self.text.insert('end', '\n')
                except tk.TclError:
                    pass
        elif t == 'episode_start':
            head = f'  Path #{e.get("path_id")} · run {e.get("run")}  '
            if e.get('scenario'):
                head = f'  Scenario "{e["scenario"]}" · path #{e.get("path_id")} · run {e.get("run")}  '
            self.put(head, 'episode')
            if e.get('task'):
                self.put('task: ' + e['task'], 'runmeta')
            self.put('expected: ' + ' → '.join(e.get('expected', [])), 'expected')
        elif t == 'assistant':
            self.put(f'[{ts}] ASSISTANT', 'role')
            if e.get('reasoning'):
                self.put('\U0001f4ad reasoning', 'reason_h')
                self.put(e['reasoning'].strip(), 'reason')
            if e.get('content'):
                self.put(e['content'].strip(), 'content')
            for tc in e.get('tool_calls') or []:
                name = tc.get('name')
                if name == 'end_task':
                    self.put(f'⏹ end_task({self.pretty(tc.get("arguments"))})', 'endtask')
                elif name == 'think':
                    args = tc.get('arguments')
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            args = {}
                    self.put('\U0001f4ad think', 'reason_h')
                    self.put((args or {}).get('thought', '').strip(), 'reason')
                else:
                    self.put(f'⚙ {name}({self.pretty(tc.get("arguments"))})', 'toolcall')
        elif t == 'tool_result':
            if e.get('name') == 'think':
                return  # the thought itself was already shown on the assistant line
            result = e.get('result') or {}
            err = result.get('status') == 'error'
            tag = 'result_err' if err else 'result_ok'
            line = f'↳ {self.pretty(result)}'
            if err and e.get('expected'):
                line += f'   (expected: {e["expected"]})'
            self.put(line, tag)
        elif t == 'nudge':
            self.put('⚠ model stopped early — nudged it to continue', 'note')
        elif t == 'error':
            self.put(f'✖ API error: {e.get("message")}', 'errline')
        elif t == 'episode_end':
            got = ' → '.join(e.get('got', [])) or '(no tool calls)'
            end = e.get('end_status')
            end_note = f' · end_task: {end}' if end else ' · end_task not called'
            if e.get('valid'):
                self.put(f'  ✔ VALID — {got}  ', 'valid')
            else:
                extra = f' · matches path #{e["matched_path_id"]}' if e.get('matched_path_id') else ''
                self.put(f'  ✖ INVALID — {got}{end_note}{extra}  ', 'invalid')
            if e.get('state_error'):
                self.put(f'⚠ db state check failed: {e["state_error"]}', 'note')
        elif t == 'run_end':
            self.put(f'■ done — {e.get("valid")} valid, {e.get("invalid")} invalid '
                     f'→ {e.get("out")}', 'done')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('trace', nargs='?', help='trace file to open (default: follow newest)')
    ap.add_argument('--shot', help=argparse.SUPPRESS)  # save a screenshot then exit (self-test)
    args = ap.parse_args()

    try:  # crisp fonts + correct pixel coords on scaled displays
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

    initial = None
    if args.trace:
        p = Path(args.trace)
        if not p.exists() and (TRACES_DIR / args.trace).exists():
            p = TRACES_DIR / args.trace
        if not p.exists():
            sys.exit(f'trace file not found: {args.trace}')
        initial = p.name

    root = tk.Tk()
    Viewer(root, initial)

    if args.shot:
        def take():
            from PIL import ImageGrab
            root.update()
            x, y = root.winfo_rootx(), root.winfo_rooty()
            w, h = root.winfo_width(), root.winfo_height()
            ImageGrab.grab(bbox=(x, y, x + w, y + h)).save(args.shot)
            root.destroy()
        root.attributes('-topmost', True)
        root.after(3000, take)

    root.mainloop()


if __name__ == '__main__':
    main()
