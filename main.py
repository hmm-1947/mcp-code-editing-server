import re
import sys
import queue
import shutil
import threading
import subprocess
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT = APP_DIR / "downloads"

def to_seconds(value):
    parts = value.strip().split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        raise ValueError("Enter time as MM:SS or HH:MM:SS.")
    nums = list(map(int, parts))
    if len(nums) == 2:
        minutes, seconds = nums
        if seconds >= 60:
            raise ValueError("Seconds must be below 60.")
        return minutes * 60 + seconds
    hours, minutes, seconds = nums
    if minutes >= 60 or seconds >= 60:
        raise ValueError("Minutes and seconds must be below 60 in HH:MM:SS.")
    return hours * 3600 + minutes * 60 + seconds

class App:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.proc = None
        self.worker = None
        self.cancelled = False
        root.title("YouTube Clip Downloader")
        root.geometry("690x590")
        root.minsize(610, 530)

        self.url = tk.StringVar()
        self.start = tk.StringVar(value="0:00")
        self.mode = tk.StringVar(value="duration")
        self.end = tk.StringVar(value="0:30")
        self.duration = tk.StringVar(value="30")
        self.folder = tk.StringVar(value=str(DEFAULT_OUTPUT))
        self.status = tk.StringVar(value="Ready")
        self.percent = tk.DoubleVar(value=0)

        body = ttk.Frame(root, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="YouTube Clip Downloader",
                  font=("Segoe UI", 18, "bold")).pack(anchor="w")
        ttk.Label(body, text="Paste a YouTube link and choose the section you want to save.",
                  foreground="#666").pack(anchor="w", pady=(2, 16))

        ttk.Label(body, text="YouTube video URL").pack(anchor="w")
        ttk.Entry(body, textvariable=self.url).pack(fill="x", pady=(5, 14))
        ttk.Label(body, text="Start time (minutes:seconds, e.g. 12:30)").pack(anchor="w")
        ttk.Entry(body, textvariable=self.start).pack(fill="x", pady=(5, 14))

        box = ttk.LabelFrame(body, text="Clip length", padding=12)
        box.pack(fill="x", pady=(0, 14))
        ttk.Radiobutton(box, text="Download until an end time",
                        variable=self.mode, value="end",
                        command=self.update_mode).grid(row=0, column=0, columnspan=2, sticky="w")
        self.end_label = ttk.Label(box, text="End time (minutes:seconds)")
        self.end_label.grid(row=1, column=0, sticky="w", padx=(24, 12), pady=(5, 12))
        self.end_entry = ttk.Entry(box, textvariable=self.end, width=18)
        self.end_entry.grid(row=1, column=1, sticky="w", pady=(5, 12))
        ttk.Radiobutton(box, text="Download for a duration",
                        variable=self.mode, value="duration",
                        command=self.update_mode).grid(row=2, column=0, columnspan=2, sticky="w")
        self.duration_label = ttk.Label(box, text="Duration (seconds)")
        self.duration_label.grid(row=3, column=0, sticky="w", padx=(24, 12), pady=(5, 0))
        self.duration_entry = ttk.Entry(box, textvariable=self.duration, width=18)
        self.duration_entry.grid(row=3, column=1, sticky="w", pady=(5, 0))

        ttk.Label(body, text="Save clips to").pack(anchor="w")
        folder_row = ttk.Frame(body)
        folder_row.pack(fill="x", pady=(5, 14))
        ttk.Entry(folder_row, textvariable=self.folder).pack(side="left", fill="x", expand=True)
        ttk.Button(folder_row, text="Browse…", command=self.browse).pack(side="left", padx=(8, 0))

        ttk.Progressbar(body, variable=self.percent, maximum=100).pack(fill="x", pady=(2, 6))
        ttk.Label(body, textvariable=self.status).pack(anchor="w")
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(14, 10))
        self.go = ttk.Button(buttons, text="Download clip", command=self.download)
        self.go.pack(side="left")
        self.stop = ttk.Button(buttons, text="Cancel", command=self.cancel, state="disabled")
        self.stop.pack(side="left", padx=8)

        ttk.Label(body, text="Activity log").pack(anchor="w", pady=(4, 4))
        log_frame = ttk.Frame(body)
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Text(log_frame, height=8, wrap="word", state="disabled", font=("Consolas", 9))
        scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.update_mode()
        root.after(100, self.poll)

    def update_mode(self):
        use_end = self.mode.get() == "end"
        self.end_entry.configure(state="normal" if use_end else "disabled")
        self.end_label.configure(state="normal" if use_end else "disabled")
        self.duration_entry.configure(state="disabled" if use_end else "normal")
        self.duration_label.configure(state="disabled" if use_end else "normal")

    def browse(self):
        folder = filedialog.askdirectory(initialdir=self.folder.get())
        if folder:
            self.folder.set(folder)

    def log_line(self, line):
        self.log.configure(state="normal")
        self.log.insert("end", line.rstrip() + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def download(self):
        if self.worker and self.worker.is_alive():
            return
        url = self.url.get().strip()
        if not re.match(r"^https?://", url, re.I):
            messagebox.showerror("Invalid URL", "Paste a complete YouTube video URL.")
            return
        try:
            start = to_seconds(self.start.get())
            if self.mode.get() == "end":
                end = to_seconds(self.end.get())
                if end <= start:
                    raise ValueError("End time must be later than start time.")
            else:
                length = int(self.duration.get().strip())
                if length <= 0:
                    raise ValueError("Duration must be greater than zero.")
                end = start + length
        except ValueError as exc:
            messagebox.showerror("Check the time values", str(exc))
            return

        folder = Path(self.folder.get()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("Folder error", str(exc))
            return
        if not shutil.which("ffmpeg"):
            messagebox.showerror("FFmpeg not found",
                "FFmpeg is required. Install it and make sure it is available in PATH.")
            return

        self.cancelled = False
        self.percent.set(0)
        self.status.set("Starting…")
        self.log_line(f"Selected section: {start}s to {end}s")
        self.go.configure(state="disabled")
        self.stop.configure(state="normal")
        self.worker = threading.Thread(target=self.run_download,
            args=(url, start, end, folder), daemon=True)
        self.worker.start()

    def run_download(self, url, start, end, folder):
        command = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--newline",
                   "--progress", "--download-sections", f"*{start}-{end}",
                   "--force-keyframes-at-cuts", "--merge-output-format", "mp4",
                   "-o", str(folder / "%(title).180B [%(id)s].%(ext)s"), url]
        try:
            self.proc = subprocess.Popen(command, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for line in self.proc.stdout:
                line = line.rstrip()
                match = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
                if match:
                    self.events.put(("progress", float(match.group(1))))
                if line:
                    self.events.put(("log", line))
            code = self.proc.wait()
            if self.cancelled:
                result = (False, "Download cancelled.")
            elif code == 0:
                result = (True, "Clip downloaded successfully.")
            else:
                result = (False, "yt-dlp failed. Check the activity log for details.")
            self.events.put(("done", *result))
        except Exception as exc:
            self.events.put(("done", False, str(exc)))
        finally:
            self.proc = None

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.status.set("Cancelling…")

    def poll(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "log":
                    self.log_line(event[1])
                elif event[0] == "progress":
                    self.percent.set(event[1])
                    self.status.set(f"Downloading… {event[1]:.1f}%")
                elif event[0] == "done":
                    success, msg = event[1], event[2]
                    self.go.configure(state="normal")
                    self.stop.configure(state="disabled")
                    self.status.set(msg)
                    self.log_line(msg)
                    if success:
                        self.percent.set(100)
                        messagebox.showinfo("Finished", msg)
                    elif not self.cancelled:
                        messagebox.showerror("Download failed", msg)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

def main():
    root = tk.Tk()
    try:
        if "vista" in ttk.Style().theme_names():
            ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()

if __name__ == "__main__":
    main()
