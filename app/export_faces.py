"""Collect photos for face retouching, with a GUI or command line."""
import argparse
import json
import multiprocessing
import os
import queue
import sys
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from detector import CUDA, MODEL_NAME, find_default_model, load_detector
from retouch_sheets import (
    CROP_MODES, DEFAULT_SHEET_FORMAT, LIMIT, MIN_FACE_SIZE, NECK_MARGIN, TOP_MARGIN, SHEET_FORMATS, RetouchOptions,
    export_retouch, validate_destination, validate_sheet_size,
)

MODES = {"Отдельные лица": "faces", "Групповые фото": "group"}

DEVICES = {"Авто": "auto", "GPU (CUDA)": "gpu", "CPU": "cpu"}


def settings_path():
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FaceRetouchSheets" / "settings.json"


def load_settings():
    try:
        saved = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def apply_defaults(args, saved):
    folder = saved.get("folder")
    if args.folder is None and isinstance(folder, str):
        args.folder = folder
    for name, allowed, default in (("mode", CROP_MODES, "faces"), ("device", DEVICES.values(), "auto"), ("format", SHEET_FORMATS, DEFAULT_SHEET_FORMAT)):
        if getattr(args, name) is None:
            value = saved.get(name)
            setattr(args, name, value if value in allowed else default)
    for name, default, maximum in (("neck", NECK_MARGIN, 3), ("top", TOP_MARGIN, 3),
                                   ("min_face_size", MIN_FACE_SIZE, 100)):
        if getattr(args, name) is None:
            value = saved.get(name)
            setattr(args, name, value if type(value) in (int, float) and 0 <= value <= maximum else default)
    for name in ("max_width", "max_height"):
        if getattr(args, name) is None:
            value = saved.get(name)
            setattr(args, name, value if type(value) is int and 1 <= value <= LIMIT else LIMIT)



def save_settings(values):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            pending = Path(file.name)
            file.write(json.dumps(values, ensure_ascii=False, indent=2) + "\n")
        pending.replace(path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


class Cancelled(RuntimeError):
    pass


def run_batch(root, model, image_format, neck, device, progress, check_cancel, log,
              *, max_width=LIMIT, max_height=LIMIT, top=TOP_MARGIN, mode="faces",
              min_face_size=MIN_FACE_SIZE):
    if mode not in CROP_MODES:
        raise ValueError("Неизвестный режим выделения лиц.")
    validate_destination(root)
    validate_sheet_size(max_width, max_height)
    if model is None or not model.is_file() or model.suffix.lower() != ".onnx":
        raise ValueError(f"Не найден детектор models/{MODEL_NAME}. Запустите install.bat для установки модели.")
    if not 0 <= neck <= 3:
        raise ValueError("Запас под шею должен быть от 0 до 3 высот лица.")
    if not 0 <= top <= 3:
        raise ValueError("Отступ сверху должен быть от 0 до 3 высот лица.")
    if not 0 <= min_face_size <= 100:
        raise ValueError("Минимальный размер лица должен быть от 0 до 100%.")
    check_cancel()
    progress(0, 0, "Загрузка детектора…")
    detector = load_detector(model, device, log)
    check_cancel()
    extra_detector = None
    if CUDA in detector.session.get_providers():
        extra_detector = lambda: load_detector(model, "gpu", lambda _: None)
    return export_retouch(root, RetouchOptions(image_format, neck, max_width, max_height, top, mode, min_face_size),
                          detector, progress, check_cancel, log, extra_detector=extra_detector)


def describe(result):
    timing = ("\nВремя: анализ {:.1f} с · раскладка {:.1f} с · запись {:.1f} с".format(*result.timings)
              if result.timings else "")
    return (f"Фото: {result.photos} · фрагментов: {result.patches} · листов: {result.sheets}\n"
            f"Без лиц: {result.no_faces} · с объединением: {result.overlaps} · ошибок: {result.errors}\n"
            f"{result.destination}{timing}")


class RetouchApp(tk.Tk):
    def __init__(self, args):
        super().__init__()
        self.title("Листы для ретуши")
        self.photos = tk.StringVar(value=args.folder or "")
        self.model = args.model.expanduser() if args.model is not None else None
        self.image_format = tk.StringVar(value=args.format)
        self.neck = tk.StringVar(value=str(args.neck))
        self.top = tk.StringVar(value=str(args.top))
        self.min_face_size = tk.StringVar(value=str(args.min_face_size))
        self.mode = tk.StringVar(value=next(label for label, value in MODES.items() if args.mode == value))
        self.max_width = tk.StringVar(value=str(args.max_width))
        self.max_height = tk.StringVar(value=str(args.max_height))
        self.device = tk.StringVar(value=next(label for label, value in DEVICES.items() if args.device == value))
        self.status = tk.StringVar(value="Выберите папку с фотографиями и нажмите «Собрать листы».")
        self.provider = tk.StringVar()
        self.events = queue.Queue()
        self.cancellation = threading.Event()
        self.worker = None
        self.closing = False
        self.result = None
        self.controls = []

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        self.path_row(frame, 0, "Папка с фото", self.photos, filedialog.askdirectory)
        settings = ttk.Frame(frame)
        settings.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(12, 16))
        settings.columnconfigure(1, weight=1, uniform="fields")
        settings.columnconfigure(3, weight=1, uniform="fields")

        def setting(row, column, label, variable, values=None):
            ttk.Label(settings, text=label).grid(
                row=row, column=column, sticky="w",
                padx=(0 if column == 0 else 24, 8), pady=5)
            if values is None:
                field = ttk.Entry(settings, textvariable=variable, width=12)
            else:
                field = ttk.Combobox(settings, textvariable=variable,
                                     values=values, width=12, state="readonly")
            field.grid(row=row, column=column + 1, sticky="ew", pady=5)
            self.controls.append(field)

        setting(0, 0, "Формат листов", self.image_format, SHEET_FORMATS)
        setting(0, 2, "Обработка", self.device, tuple(DEVICES))
        ttk.Label(settings, text="Режим выделения").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=5)
        mode_field = ttk.Combobox(settings, textvariable=self.mode, values=tuple(MODES),
                                  width=20, state="readonly")
        mode_field.grid(row=1, column=1, columnspan=3, sticky="ew", pady=5)
        self.controls.append(mode_field)
        setting(2, 0, "Запас сверху", self.top)
        setting(2, 2, "Запас снизу (шея)", self.neck)
        ttk.Label(settings, text="Запас: от 0 до 3 высот лица. 0,5 — половина высоты лица.").grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(2, 12))
        setting(4, 0, "Макс. ширина, px", self.max_width)
        setting(4, 2, "Макс. высота, px", self.max_height)
        ttk.Label(settings, text="До 12 000 px по каждой стороне. Размер листов подбирается автоматически.").grid(
            row=5, column=0, columnspan=4, sticky="w", pady=(2, 0))

        setting(6, 0, "Мин. размер лица, %", self.min_face_size)
        ttk.Label(settings, text="От размера самого крупного лица в кадре (0 — без фильтра).",
                  ).grid(row=7, column=0, columnspan=4, sticky="w", pady=(2, 0))

        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, columnspan=3, sticky="ew")
        self.start_button = ttk.Button(buttons, text="Собрать листы", command=self.start_export)
        self.start_button.pack(side="left")
        self.controls.append(self.start_button)
        self.cancel_button = ttk.Button(buttons, text="Отмена", command=self.cancel_export, state="disabled")
        self.cancel_button.pack(side="left", padx=8)
        self.result_button = ttk.Button(buttons, text="Открыть папку с листами", command=self.open_result, state="disabled")
        self.result_button.pack(side="right")

        self.progress = ttk.Progressbar(frame, maximum=100)
        self.progress.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(16, 6))
        self.update_idletasks()
        text_width = max(settings.winfo_reqwidth(), buttons.winfo_reqwidth())
        ttk.Label(frame, textvariable=self.provider, wraplength=text_width).grid(
            row=4, column=0, columnspan=3, sticky="w")
        ttk.Label(frame, textvariable=self.status, wraplength=text_width).grid(
            row=5, column=0, columnspan=3, sticky="w")
        self.protocol("WM_DELETE_WINDOW", self.close_window)
        self.bind("<Escape>", lambda _: self.cancel_export())
        self.after(80, self.poll_events)

    def path_row(self, frame, index, label, variable, browse):
        def select():
            selected = browse()
            if selected:
                variable.set(selected)

        ttk.Label(frame, text=label).grid(row=index, column=0, sticky="w", padx=(0, 12), pady=4)
        entry = ttk.Entry(frame, textvariable=variable)
        entry.grid(row=index, column=1, sticky="ew", pady=4)
        button = ttk.Button(frame, text="Обзор…", command=select)
        button.grid(row=index, column=2, padx=(8, 0), pady=4)
        self.controls.extend((entry, button))

    def remember_settings(self):
        saved = load_settings()
        saved.update(folder=self.photos.get().strip(), format=self.image_format.get(),
                     device=DEVICES[self.device.get()], mode=MODES[self.mode.get()])
        for name, maximum in (("neck", 3), ("top", 3), ("min_face_size", 100)):
            try:
                value = float(getattr(self, name).get().replace(",", "."))
                if 0 <= value <= maximum:
                    saved[name] = value
            except ValueError:
                pass
        for name in ("max_width", "max_height"):
            try:
                value = int(getattr(self, name).get())
                if 1 <= value <= LIMIT:
                    saved[name] = value
            except ValueError:
                pass
        try:
            save_settings(saved)
        except OSError as exc:
            print(f"Не удалось сохранить настройки: {exc}", file=sys.stderr)

    def start_export(self):
        if self.worker is not None:
            return
        try:
            if not self.photos.get().strip():
                raise ValueError("Укажите папку съёмки.")
            root = Path(self.photos.get().strip()).expanduser().resolve()
            model = self.model
            neck = float(self.neck.get().replace(",", "."))
            top = float(self.top.get().replace(",", "."))
            min_face_size = float(self.min_face_size.get().replace(",", "."))
            if not 0 <= min_face_size <= 100:
                raise ValueError("Минимальный размер лица должен быть от 0 до 100%.")
            image_format = self.image_format.get()
            device = DEVICES[self.device.get()]
            mode = MODES[self.mode.get()]
            try:
                max_width, max_height = int(self.max_width.get()), int(self.max_height.get())
            except ValueError as exc:
                raise ValueError("Введите целые числа для ширины и высоты листа.") from exc
            validate_sheet_size(max_width, max_height)
        except (ValueError, OSError, RuntimeError) as exc:
            messagebox.showerror(self.title(), str(exc), parent=self)
            return

        def check_cancel():
            if self.cancellation.is_set():
                raise Cancelled("Экспорт отменён.")

        def task():
            try:
                result = run_batch(root, model, image_format, neck, device,
                                   lambda *data: self.events.put(("progress", data)), check_cancel,
                                   lambda text: self.events.put(("log", text)),
                                   max_width=max_width, max_height=max_height, top=top, mode=mode,
                                   min_face_size=min_face_size)
                self.events.put(("done", result))
            except Cancelled as exc:
                self.events.put(("cancelled", str(exc)))
            except Exception as exc:
                self.events.put(("error", str(exc)))

        self.remember_settings()
        self.cancellation.clear()
        self.provider.set("")
        self.result = None
        self.result_button.state(["disabled"])
        self.cancel_button.state(["!disabled"])
        for control in self.controls:
            control.state(["disabled"])
        self.worker = threading.Thread(target=task, daemon=True)
        self.worker.start()

    def cancel_export(self):
        if self.worker is not None:
            self.cancellation.set()
            self.cancel_button.state(["disabled"])
            self.status.set("Отмена…")

    def close_window(self):
        self.remember_settings()
        if self.worker is None:
            self.destroy()
        else:
            self.closing = True
            self.cancel_export()

    def poll_events(self):
        try:
            for _ in range(100):
                kind, data = self.events.get_nowait()
                if kind == "progress":
                    done, total, label = data
                    if total:
                        self.progress.stop()
                        self.progress.configure(mode="determinate", value=100 * done / total)
                    elif str(self.progress.cget("mode")) != "indeterminate":
                        self.progress.configure(mode="indeterminate")
                        self.progress.start(12)
                    if not self.cancellation.is_set():
                        self.status.set(label)
                elif kind == "log":
                    if data.startswith(("Детектор SCRFD:", "CUDA недоступна")):
                        self.provider.set(data)
                    elif data.startswith(("Анализ:", "Раскладка:", "Второй GPU-детектор", "Параллельная раскладка")):
                        print(data, flush=True)
                else:
                    self.worker = None
                    if self.closing:
                        self.destroy()
                        return
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=100 if kind == "done" else 0)
                    self.cancel_button.state(["disabled"])
                    for control in self.controls:
                        control.state(["!disabled"])
                    if kind == "done":
                        self.result = data.destination
                        self.status.set(describe(data))
                        print(describe(data), flush=True)
                        self.result_button.state(["!disabled"])
                    else:
                        self.status.set(data)
                        if kind == "error":
                            messagebox.showerror(self.title(), data, parent=self)
        except queue.Empty:
            pass
        self.after(80, self.poll_events)

    def open_result(self):
        if self.result is not None:
            try:
                os.startfile(str(self.result))
            except OSError as exc:
                messagebox.showerror(self.title(), str(exc), parent=self)


def main():
    # pythonw has no console streams; native model wrappers may still print.
    if sys.stdout is None or sys.stderr is None:
        log_path = settings_path().parent / "runtime.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stream = log_path.open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", nargs="?", help="папка фотографий")
    parser.add_argument("--model", type=Path, default=find_default_model())
    parser.add_argument("--device", choices=("auto", "gpu", "cpu"))
    parser.add_argument("--format", choices=SHEET_FORMATS)
    parser.add_argument("--neck", type=float)
    parser.add_argument("--mode", choices=CROP_MODES, help="faces — отдельные лица; group — все лица фото одним прямоугольником")
    parser.add_argument("--top", type=float, help="отступ сверху в высотах лица (0–3)")
    parser.add_argument("--min-face-size", type=float, help="минимальный размер лица относительно крупнейшего (0–100%, 0 — без фильтра)")
    parser.add_argument("--max-width", type=int, help="максимальная ширина листа в px")
    parser.add_argument("--max-height", type=int, help="максимальная высота листа в px")
    parser.add_argument("--cli", action="store_true", help="экспорт без окна")
    args = parser.parse_args()
    apply_defaults(args, {} if args.cli else load_settings())
    if not args.cli:
        RetouchApp(args).mainloop()
        return 0
    if not args.folder or not args.model:
        parser.error("Для --cli укажите папку фотографий и модель через --model.")
    try:
        result = run_batch(Path(args.folder).expanduser().resolve(), args.model.expanduser(), args.format,
                           args.neck, args.device, lambda done, total, label: print(
                               f"[{done}/{total}] {label}" if total else label, flush=True),
                           lambda: None, lambda text: print(text, flush=True),
                           max_width=args.max_width, max_height=args.max_height, top=args.top, mode=args.mode,
                           min_face_size=args.min_face_size)
    except KeyboardInterrupt:
        print("Экспорт отменён.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(describe(result))
    return 2 if result.errors else 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
