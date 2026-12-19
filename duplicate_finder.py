#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Duplicate file finder/remover with GUI.

Features:
- Compare files by SHA-256 hash (size pre-filter).
- Two modes:
  1) Reference directory + scan directory: find files in scan dir that duplicate files in reference dir.
  2) Single directory: find duplicates within one directory.
- Manual confirmation before deletion.
- Preview panel to visually compare original and duplicate (thumbnails).
"""

from __future__ import annotations

import hashlib
import logging
import os
import queue
import sys
import threading
import tkinter as tk
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Dict, Iterable, List, Optional, Tuple

# Optional Pillow for better previews
try:
    from PIL import Image, ImageTk  # type: ignore

    PIL_AVAILABLE = True
except Exception:
    Image = None  # type: ignore
    ImageTk = None  # type: ignore
    PIL_AVAILABLE = False


APP_TITLE = "Поиск и удаление дубликатов файлов"
APP_DIR = Path(__file__).resolve().parent
LOG_FILE = APP_DIR / "duplicate_finder.log"
HASH_CHUNK = 1024 * 1024  # 1 MiB

logger = logging.getLogger("duplicate_finder")


def setup_logging() -> None:
    """Configure logging to a rotating file next to the script."""
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    if logger.handlers:
        return

    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            LOG_FILE,
            maxBytes=2 * 1024 * 1024,  # 2 MB per file
            backupCount=3,
            encoding="utf-8",
        )
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)-8s | %(threadName)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        logger.addHandler(handler)
        logger.info("Логирование запущено: %s", LOG_FILE)
    except Exception as exc:
        # Logging must never prevent the GUI from running.
        print(f"Не удалось открыть лог-файл {LOG_FILE}: {exc}", file=sys.stderr)


def human_size(num: int) -> str:
    size = float(num)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if size < 1024 or unit == "ТБ":
            if unit == "Б":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{num} Б"


def file_sha256(path: Path, cancel: threading.Event) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            if cancel.is_set():
                raise RuntimeError("Сканирование отменено")
            chunk = f.read(HASH_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def iter_files(root: Path) -> Iterable[Path]:
    # Walk recursively, skip directories we cannot access.
    for dirpath, dirnames, filenames in os.walk(root):
        # Sort for deterministic order
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in filenames:
            p = base / name
            # Skip symlinks to avoid surprises
            try:
                if p.is_symlink():
                    continue
                if not p.is_file():
                    continue
            except OSError:
                continue
            yield p


@dataclass
class FileInfo:
    path: Path
    size: int
    sha256: str = ""


@dataclass
class DuplicateGroup:
    """A group where `original` is the kept/reference file and `duplicates` are matches."""

    original: FileInfo
    duplicates: List[FileInfo] = field(default_factory=list)


class DuplicateFinderApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        logger.info("Запуск приложения")
        self.title(APP_TITLE)
        self.geometry("1200x760")
        self.minsize(1000, 640)

        self.mode_var = tk.StringVar(value="ref")  # "ref" or "single"
        self.ref_dir_var = tk.StringVar()
        self.scan_dir_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Готово.")
        self.progress_var = tk.DoubleVar(value=0.0)

        self.groups: List[DuplicateGroup] = []
        self.item_to_path: Dict[str, Path] = {}
        self.path_to_info: Dict[str, FileInfo] = {}
        self.group_by_iid: Dict[str, DuplicateGroup] = {}
        self.dup_item_by_path: Dict[str, str] = {}

        self._scan_thread: Optional[threading.Thread] = None
        self._cancel_event = threading.Event()
        self._ui_queue: "queue.Queue[Tuple[str, object]]" = queue.Queue()

        self._preview_orig_img: Optional[tk.PhotoImage] = None
        self._preview_dup_img: Optional[tk.PhotoImage] = None

        self._build_ui()
        self._poll_queue()

    # ----------------------------- UI -----------------------------
    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        top = ttk.Frame(self, padding=10)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)

        mode_frame = ttk.LabelFrame(top, text="Режим", padding=8)
        mode_frame.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 8))
        ttk.Radiobutton(
            mode_frame,
            text="Сравнить с эталонной директорией (искать дубликаты эталона в другой папке)",
            variable=self.mode_var,
            value="ref",
            command=self._on_mode_change,
        ).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(
            mode_frame,
            text="Искать дубликаты внутри одной директории",
            variable=self.mode_var,
            value="single",
            command=self._on_mode_change,
        ).grid(row=1, column=0, sticky="w", pady=(4, 0))

        # Reference dir
        self.ref_label = ttk.Label(top, text="Эталонная директория:")
        self.ref_label.grid(row=1, column=0, sticky="w")
        self.ref_entry = ttk.Entry(top, textvariable=self.ref_dir_var)
        self.ref_entry.grid(row=1, column=1, sticky="ew", padx=6)
        self.ref_btn = ttk.Button(top, text="Выбрать...", command=self._choose_ref_dir)
        self.ref_btn.grid(row=1, column=2, sticky="ew")

        # Scan dir
        self.scan_label = ttk.Label(top, text="Директория для поиска дубликатов:")
        self.scan_label.grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.scan_entry = ttk.Entry(top, textvariable=self.scan_dir_var)
        self.scan_entry.grid(row=2, column=1, sticky="ew", padx=6, pady=(6, 0))
        self.scan_btn = ttk.Button(top, text="Выбрать...", command=self._choose_scan_dir)
        self.scan_btn.grid(row=2, column=2, sticky="ew", pady=(6, 0))

        # Actions
        actions = ttk.Frame(top)
        actions.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        actions.columnconfigure(6, weight=1)

        self.scan_button = ttk.Button(actions, text="Найти дубликаты", command=self.start_scan)
        self.scan_button.grid(row=0, column=0, padx=(0, 6))
        self.cancel_button = ttk.Button(actions, text="Отмена", command=self.cancel_scan, state="disabled")
        self.cancel_button.grid(row=0, column=1, padx=(0, 6))
        self.delete_sel_button = ttk.Button(
            actions, text="Удалить выбранные дубликаты...", command=self.delete_selected, state="disabled"
        )
        self.delete_sel_button.grid(row=0, column=2, padx=(0, 6))
        self.delete_all_button = ttk.Button(
            actions, text="Удалить все найденные дубликаты...", command=self.delete_all, state="disabled"
        )
        self.delete_all_button.grid(row=0, column=3, padx=(0, 6))
        self.open_folder_button = ttk.Button(actions, text="Открыть папку файла", command=self.open_selected_folder)
        self.open_folder_button.grid(row=0, column=4, padx=(0, 6))

        self.progress = ttk.Progressbar(actions, variable=self.progress_var, maximum=100)
        self.progress.grid(row=0, column=6, sticky="ew", padx=(10, 0))

        # Main content: results + preview
        content = ttk.Panedwindow(self, orient=tk.HORIZONTAL)
        content.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))

        left = ttk.Frame(content, padding=(0, 0, 6, 0))
        right = ttk.Frame(content, padding=(6, 0, 0, 0))
        content.add(left, weight=3)
        content.add(right, weight=2)

        left.rowconfigure(1, weight=1)
        left.columnconfigure(0, weight=1)

        ttk.Label(left, text="Результаты (группы: оригинал / дубликаты):").grid(row=0, column=0, sticky="w")
        self.tree = ttk.Treeview(
            left,
            columns=("type", "size", "hash", "path"),
            show="tree headings",
            selectmode="extended",
        )
        self.tree.grid(row=1, column=0, sticky="nsew")
        self.tree.heading("#0", text="Файл")
        self.tree.heading("type", text="Тип")
        self.tree.heading("size", text="Размер")
        self.tree.heading("hash", text="SHA-256")
        self.tree.heading("path", text="Путь")
        self.tree.column("#0", width=260, anchor="w")
        self.tree.column("type", width=90, anchor="w")
        self.tree.column("size", width=90, anchor="e")
        self.tree.column("hash", width=180, anchor="w")
        self.tree.column("path", width=520, anchor="w")

        tree_scroll_y = ttk.Scrollbar(left, orient=tk.VERTICAL, command=self.tree.yview)
        tree_scroll_y.grid(row=1, column=1, sticky="ns")
        tree_scroll_x = ttk.Scrollbar(left, orient=tk.HORIZONTAL, command=self.tree.xview)
        tree_scroll_x.grid(row=2, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=tree_scroll_y.set, xscrollcommand=tree_scroll_x.set)

        self.tree.bind("<<TreeviewSelect>>", self._on_selection_change)
        self.tree.bind("<Double-1>", lambda _e: self.open_selected_folder())

        # Preview panel
        right.rowconfigure(2, weight=1)
        right.columnconfigure(0, weight=1)
        right.columnconfigure(1, weight=1)

        ttk.Label(right, text="Сравнение (оригинал слева, выбранный файл справа):").grid(
            row=0, column=0, columnspan=2, sticky="w"
        )

        self.orig_frame = ttk.LabelFrame(right, text="Оригинал / эталон", padding=8)
        self.orig_frame.grid(row=1, column=0, sticky="nsew", padx=(0, 4), pady=(6, 0))
        self.dup_frame = ttk.LabelFrame(right, text="Дубликат / выбранный файл", padding=8)
        self.dup_frame.grid(row=1, column=1, sticky="nsew", padx=(4, 0), pady=(6, 0))

        self.orig_preview = ttk.Label(self.orig_frame, text="Нет выбора", anchor="center")
        self.orig_preview.pack(fill="both", expand=True)
        self.orig_info = tk.Text(self.orig_frame, height=6, wrap="word")
        self.orig_info.pack(fill="x", expand=False, pady=(8, 0))
        self.orig_info.configure(state="disabled")

        self.dup_preview = ttk.Label(self.dup_frame, text="Нет выбора", anchor="center")
        self.dup_preview.pack(fill="both", expand=True)
        self.dup_info = tk.Text(self.dup_frame, height=6, wrap="word")
        self.dup_info.pack(fill="x", expand=False, pady=(8, 0))
        self.dup_info.configure(state="disabled")

        hint = (
            "Подсказка: выберите файл в списке слева. Для удаления отметьте/выделите строки с типом 'Дубликат' "
            "и нажмите 'Удалить выбранные...'. Удаление выполняется только после подтверждения."
        )
        if not PIL_AVAILABLE:
            hint += "\nДля миниатюр изображений рекомендуется установить Pillow: pip install pillow (не обязательно)."
        self.hint_label = ttk.Label(right, text=hint, foreground="#444444", wraplength=420, justify="left")
        self.hint_label.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))

        # Status bar
        status = ttk.Frame(self, padding=(10, 0, 10, 10))
        status.grid(row=2, column=0, sticky="ew")
        status.columnconfigure(0, weight=1)
        ttk.Label(status, textvariable=self.status_var).grid(row=0, column=0, sticky="w")

        self._on_mode_change()

    def _on_mode_change(self) -> None:
        mode = self.mode_var.get()
        ref_state = "normal" if mode == "ref" else "disabled"
        self.ref_entry.configure(state=ref_state)
        self.ref_btn.configure(state=ref_state)
        self.ref_label.configure(state=ref_state)
        if mode == "single":
            self.scan_label.configure(text="Директория для поиска:")
        else:
            self.scan_label.configure(text="Директория для поиска дубликатов:")
        # Clear ref dir when switching to single (optional convenience)
        # Keep value; user might switch back.

    def _choose_ref_dir(self) -> None:
        path = filedialog.askdirectory(title="Выберите эталонную директорию")
        if path:
            self.ref_dir_var.set(path)

    def _choose_scan_dir(self) -> None:
        path = filedialog.askdirectory(title="Выберите директорию для поиска")
        if path:
            self.scan_dir_var.set(path)

    # ----------------------------- Scanning -----------------------------
    def start_scan(self) -> None:
        if self._scan_thread and self._scan_thread.is_alive():
            logger.warning("Попытка запустить сканирование, пока уже выполняется другое")
            messagebox.showwarning("Сканирование", "Сканирование уже выполняется.")
            return

        mode = self.mode_var.get()
        scan_dir = Path(self.scan_dir_var.get().strip())
        ref_dir = Path(self.ref_dir_var.get().strip()) if mode == "ref" else None
        logger.info("Запрос сканирования: режим=%s, эталон=%s, поиск=%s", mode, ref_dir, scan_dir)

        if not self.scan_dir_var.get().strip():
            logger.error("Сканирование не запущено: не выбрана директория поиска")
            messagebox.showerror("Ошибка", "Выберите директорию для поиска.")
            return
        if not scan_dir.exists() or not scan_dir.is_dir():
            logger.error("Сканирование не запущено: директория поиска не найдена: %s", scan_dir)
            messagebox.showerror("Ошибка", f"Директория для поиска не найдена:\n{scan_dir}")
            return
        if mode == "ref":
            if not self.ref_dir_var.get().strip():
                logger.error("Сканирование не запущено: не выбрана эталонная директория")
                messagebox.showerror("Ошибка", "Выберите эталонную директорию.")
                return
            if ref_dir is None or not ref_dir.exists() or not ref_dir.is_dir():
                logger.error("Сканирование не запущено: эталонная директория не найдена: %s", ref_dir)
                messagebox.showerror("Ошибка", f"Эталонная директория не найдена:\n{ref_dir}")
                return
            try:
                if scan_dir.resolve() == ref_dir.resolve():
                    logger.error("Сканирование не запущено: эталонная директория совпадает с директорией поиска: %s", ref_dir)
                    messagebox.showerror(
                        "Ошибка",
                        "Эталонная директория и директория поиска совпадают.\n"
                        "Для поиска внутри одной папки выберите режим 'Искать дубликаты внутри одной директории'.",
                    )
                    return
            except OSError as exc:
                logger.warning("Не удалось проверить совпадение путей: %s", exc)

        self._cancel_event.clear()
        self._set_scanning_state(True)
        self._clear_results()
        self.status_var.set("Сканирование...")
        self.progress_var.set(0.0)

        self._scan_thread = threading.Thread(
            target=self._scan_worker,
            args=(mode, ref_dir, scan_dir, self._cancel_event),
            daemon=True,
        )
        self._scan_thread.start()
    def cancel_scan(self) -> None:
        if self._scan_thread and self._scan_thread.is_alive():
            logger.info("Пользователь отменил сканирование")
            self._cancel_event.set()
            self.status_var.set("Отмена сканирования...")

    def _set_scanning_state(self, scanning: bool) -> None:
        self.scan_button.configure(state="disabled" if scanning else "normal")
        self.cancel_button.configure(state="normal" if scanning else "disabled")
        if scanning:
            self.delete_sel_button.configure(state="disabled")
            self.delete_all_button.configure(state="disabled")

    def _clear_tree_view(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.item_to_path.clear()
        self.path_to_info.clear()
        self.group_by_iid.clear()
        self.dup_item_by_path.clear()
        self._set_preview(None, None)

    def _clear_results(self) -> None:
        self._clear_tree_view()
        self.groups.clear()

    def _scan_worker(self, mode: str, ref_dir: Optional[Path], scan_dir: Path, cancel: threading.Event) -> None:
        logger.info("Поток сканирования запущен: режим=%s", mode)
        try:
            if mode == "ref":
                assert ref_dir is not None
                groups = self._scan_ref_mode(ref_dir, scan_dir, cancel)
            else:
                groups = self._scan_single_mode(scan_dir, cancel)
            logger.info(
                "Сканирование завершено: групп=%d, дубликатов=%d",
                len(groups),
                sum(len(g.duplicates) for g in groups),
            )
            self._ui_queue.put(("result", groups))
        except Exception as e:
            logger.exception("Ошибка в потоке сканирования: %s", e)
            self._ui_queue.put(("error", e))

    def _scan_ref_mode(self, ref_dir: Path, scan_dir: Path, cancel: threading.Event) -> List[DuplicateGroup]:
        self._ui_queue.put(("status", "Индексирование эталонной директории..."))
        ref_files = list(iter_files(ref_dir))
        total_ref = len(ref_files)
        ref_by_size: Dict[int, List[FileInfo]] = {}
        for i, p in enumerate(ref_files, 1):
            if cancel.is_set():
                raise RuntimeError("Сканирование отменено")
            try:
                st = p.stat()
            except OSError:
                continue
            info = FileInfo(path=p, size=st.st_size)
            ref_by_size.setdefault(st.st_size, []).append(info)
            if i % 50 == 0 or i == total_ref:
                pct = (i / total_ref * 20.0) if total_ref else 20.0
                self._ui_queue.put(("progress", pct))
                self._ui_queue.put(("status", f"Индексирование эталона: {i}/{total_ref} файлов"))

        # Hash reference files lazily (only sizes that appear in scan)
        ref_hash_cache: Dict[str, FileInfo] = {}
        ref_hash_by_size: Dict[int, Dict[str, FileInfo]] = {}

        self._ui_queue.put(("status", "Сканирование директории и сравнение по хэшу..."))
        scan_files = list(iter_files(scan_dir))
        total_scan = len(scan_files)

        groups_by_ref: Dict[str, DuplicateGroup] = {}
        matched_count = 0
        hashed_scan = 0

        for i, p in enumerate(scan_files, 1):
            if cancel.is_set():
                raise RuntimeError("Сканирование отменено")
            try:
                st = p.stat()
            except OSError:
                continue
            size = st.st_size
            same_size_refs = ref_by_size.get(size)
            if not same_size_refs:
                if i % 20 == 0 or i == total_scan:
                    pct = 20.0 + (i / total_scan * 80.0 if total_scan else 80.0)
                    self._ui_queue.put(("progress", pct))
                    self._ui_queue.put(("status", f"Проверка файлов: {i}/{total_scan} (найдено дубликатов: {matched_count})"))
                continue

            # Ensure reference hashes for this size
            size_map = ref_hash_by_size.get(size)
            if size_map is None:
                size_map = {}
                for r in same_size_refs:
                    if not r.sha256:
                        try:
                            r.sha256 = file_sha256(r.path, cancel)
                        except OSError:
                            continue
                    size_map.setdefault(r.sha256, r)  # first reference wins
                    ref_hash_cache[str(r.path)] = r
                ref_hash_by_size[size] = size_map

            # Hash scan file
            try:
                scan_hash = file_sha256(p, cancel)
            except OSError:
                continue
            hashed_scan += 1
            ref_match = size_map.get(scan_hash)
            if ref_match is not None:
                key = str(ref_match.path)
                grp = groups_by_ref.get(key)
                if grp is None:
                    grp = DuplicateGroup(original=ref_match, duplicates=[])
                    groups_by_ref[key] = grp
                dup_info = FileInfo(path=p, size=size, sha256=scan_hash)
                # Avoid adding the same file twice
                if not any(str(d.path) == str(p) for d in grp.duplicates):
                    grp.duplicates.append(dup_info)
                    matched_count += 1

            if i % 5 == 0 or i == total_scan:
                pct = 20.0 + (i / total_scan * 80.0 if total_scan else 80.0)
                self._ui_queue.put(("progress", pct))
                self._ui_queue.put((
                    "status",
                    f"Проверка файлов: {i}/{total_scan} | хэшировано: {hashed_scan} | найдено дубликатов: {matched_count}",
                ))

        # Sort groups and duplicates for stable display
        groups = list(groups_by_ref.values())
        groups.sort(key=lambda g: str(g.original.path).lower())
        for g in groups:
            g.duplicates.sort(key=lambda d: str(d.path).lower())
        self._ui_queue.put(("progress", 100.0))
        return groups

    def _scan_single_mode(self, scan_dir: Path, cancel: threading.Event) -> List[DuplicateGroup]:
        self._ui_queue.put(("status", "Сбор списка файлов..."))
        files = list(iter_files(scan_dir))
        total = len(files)

        by_size: Dict[int, List[FileInfo]] = {}
        for i, p in enumerate(files, 1):
            if cancel.is_set():
                raise RuntimeError("Сканирование отменено")
            try:
                st = p.stat()
            except OSError:
                continue
            by_size.setdefault(st.st_size, []).append(FileInfo(path=p, size=st.st_size))
            if i % 100 == 0 or i == total:
                pct = (i / total * 15.0) if total else 15.0
                self._ui_queue.put(("progress", pct))
                self._ui_queue.put(("status", f"Сбор файлов: {i}/{total}"))

        # Only sizes with potential duplicates
        candidates: List[FileInfo] = []
        for size, infos in by_size.items():
            if len(infos) > 1:
                candidates.extend(infos)
        # Sort by size desc then path for nicer progress
        candidates.sort(key=lambda x: (-x.size, str(x.path).lower()))

        total_c = len(candidates)
        self._ui_queue.put(("status", f"Хэширование кандидатов: 0/{total_c}"))
        by_hash: Dict[str, List[FileInfo]] = {}
        for i, info in enumerate(candidates, 1):
            if cancel.is_set():
                raise RuntimeError("Сканирование отменено")
            try:
                info.sha256 = file_sha256(info.path, cancel)
            except OSError:
                continue
            by_hash.setdefault(info.sha256, []).append(info)
            if i % 5 == 0 or i == total_c:
                pct = 15.0 + (i / total_c * 85.0 if total_c else 85.0)
                self._ui_queue.put(("progress", pct))
                self._ui_queue.put(("status", f"Хэширование кандидатов: {i}/{total_c}"))

        groups: List[DuplicateGroup] = []
        for _h, infos in by_hash.items():
            if len(infos) < 2:
                continue
            # Keep the first as "original" (deterministic: earliest path)
            infos.sort(key=lambda x: str(x.path).lower())
            original = infos[0]
            dups = infos[1:]
            groups.append(DuplicateGroup(original=original, duplicates=dups))

        groups.sort(key=lambda g: str(g.original.path).lower())
        for g in groups:
            g.duplicates.sort(key=lambda d: str(d.path).lower())
        self._ui_queue.put(("progress", 100.0))
        return groups
    # ----------------------------- UI queue / results -----------------------------
    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "status":
                    self.status_var.set(str(payload))
                elif kind == "progress":
                    try:
                        self.progress_var.set(float(payload))
                    except Exception:
                        pass
                elif kind == "error":
                    self._handle_scan_error(payload)
                elif kind == "result":
                    self._handle_scan_result(payload)  # type: ignore[arg-type]
        except queue.Empty:
            pass
        finally:
            self.after(100, self._poll_queue)

    def _handle_scan_error(self, payload: object) -> None:
        self._set_scanning_state(False)
        self.progress_var.set(0.0)
        msg = str(payload)
        if isinstance(payload, RuntimeError) and ("отмен" in msg.lower() or "cancel" in msg.lower()):
            logger.info("Сканирование отменено (обработано в UI)")
            self.status_var.set("Сканирование отменено.")
            return
        logger.error("Ошибка сканирования (UI): %s", payload)
        self.status_var.set("Ошибка при сканировании.")
        messagebox.showerror("Ошибка", f"Не удалось выполнить сканирование:\n{payload}")

    def _handle_scan_result(self, groups: List[DuplicateGroup]) -> None:
        self._set_scanning_state(False)
        # Populate first (it clears maps/tree, but must NOT clear self.groups),
        # then store the final result and compute counts from the stored list.
        self._populate_tree(groups)
        self.groups = groups
        dup_count = sum(len(g.duplicates) for g in self.groups)
        group_count = len(self.groups)
        logger.info("Результаты применены в UI: групп=%d, дубликатов=%d", group_count, dup_count)
        if dup_count == 0:
            self.status_var.set("Готово. Дубликаты не найдены.")
            self.delete_sel_button.configure(state="disabled")
            self.delete_all_button.configure(state="disabled")
        else:
            self.status_var.set(f"Готово. Найдено групп: {group_count}, дубликатов: {dup_count}.")
            self.delete_sel_button.configure(state="normal")
            self.delete_all_button.configure(state="normal")
        self.progress_var.set(100.0)

    def _populate_tree(self, groups: List[DuplicateGroup]) -> None:
        self._clear_tree_view()
        for idx, group in enumerate(groups, 1):
            orig = group.original
            group_title = f"Группа {idx}: {orig.path.name} ({len(group.duplicates)} дубл.)"
            group_iid = self.tree.insert("", "end", text=group_title, open=True, values=("", "", "", ""))
            self.group_by_iid[group_iid] = group

            orig_iid = self.tree.insert(
                group_iid,
                "end",
                text=orig.path.name,
                values=("Оригинал", human_size(orig.size), (orig.sha256[:16] + "…") if orig.sha256 else "", str(orig.path)),
            )
            self._register_item(orig_iid, orig, group)

            for dup in group.duplicates:
                dup_iid = self.tree.insert(
                    group_iid,
                    "end",
                    text=dup.path.name,
                    values=("Дубликат", human_size(dup.size), (dup.sha256[:16] + "…") if dup.sha256 else "", str(dup.path)),
                )
                self._register_item(dup_iid, dup, group)
                self.dup_item_by_path[str(dup.path)] = dup_iid

        # Expand nothing extra; groups already open.
        if groups:
            # Select first duplicate if exists, else first original
            first_group = next(iter(self.group_by_iid.keys()))
            children = self.tree.get_children(first_group)
            if len(children) > 1:
                self.tree.selection_set(children[1])
                self.tree.focus(children[1])
                self.tree.see(children[1])
            elif children:
                self.tree.selection_set(children[0])
                self.tree.focus(children[0])

    def _register_item(self, iid: str, info: FileInfo, group: DuplicateGroup) -> None:
        self.item_to_path[iid] = info.path
        self.path_to_info[str(info.path)] = info
        # Also map the child iid to its group for quick lookup
        self.group_by_iid[iid] = group

    # ----------------------------- Selection / preview -----------------------------
    def _on_selection_change(self, _event: object = None) -> None:
        sel = self.tree.selection()
        if not sel:
            self._set_preview(None, None)
            return
        # Use last selected item
        iid = sel[-1]
        path = self.item_to_path.get(iid)
        if path is None:
            # Maybe a group node selected: show original of that group
            group = self.group_by_iid.get(iid)
            if group:
                self._set_preview(group.original, group.original)
            return
        group = self.group_by_iid.get(iid)
        if group is None:
            self._set_preview(None, None)
            return
        selected_info = self.path_to_info.get(str(path))
        self._set_preview(group.original, selected_info)

    def _set_text(self, widget: tk.Text, text: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def _make_preview(self, path: Optional[Path]) -> Tuple[Optional[tk.PhotoImage], str]:
        if path is None:
            return None, "Нет выбора"
        if not path.exists():
            return None, f"Файл не найден:\n{path}"

        suffix = path.suffix.lower()
        image_exts = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}
        if suffix in image_exts:
            # Prefer Pillow for reliable thumbnails
            if PIL_AVAILABLE:
                try:
                    with Image.open(path) as img:  # type: ignore[union-attr]
                        img = img.copy()
                    # Convert to a displayable mode
                    if img.mode not in ("RGB", "RGBA"):
                        img = img.convert("RGBA")
                    img.thumbnail((420, 320))
                    photo = ImageTk.PhotoImage(img)  # type: ignore[union-attr]
                    return photo, ""
                except Exception:
                    # Fall back to Tk loader below
                    pass
            # Tk PhotoImage fallback (limited formats, no scaling)
            if suffix in {".png", ".gif"}:
                try:
                    photo = tk.PhotoImage(file=str(path))
                    # crude downscale for very large images
                    w, h = photo.width(), photo.height()
                    factor = max(1, max(w // 420, h // 320))
                    if factor > 1:
                        photo = photo.subsample(factor, factor)
                    return photo, ""
                except Exception:
                    return None, "Не удалось загрузить изображение для предпросмотра."
            return None, "Предпросмотр этого формата изображения недоступен без Pillow.\n(Можно установить: pip install pillow)"

        # Non-image: show a simple placeholder text
        return None, "Предпросмотр доступен для изображений.\nДля других файлов сравнивайте имя, размер и хэш."

    def _format_info(self, info: Optional[FileInfo]) -> str:
        if info is None:
            return "Файл не выбран."
        p = info.path
        exists = p.exists()
        lines = [
            f"Имя: {p.name}",
            f"Размер: {human_size(info.size)} ({info.size} байт)",
            f"SHA-256: {info.sha256 or '—'}",
            f"Путь: {p}",
            f"Статус: {'существует' if exists else 'НЕ НАЙДЕН'}",
        ]
        return "\n".join(lines)

    def _set_preview(self, original: Optional[FileInfo], selected: Optional[FileInfo]) -> None:
        # Original side
        orig_path = original.path if original else None
        o_img, o_msg = self._make_preview(orig_path)
        self._preview_orig_img = o_img
        if o_img is not None:
            self.orig_preview.configure(image=o_img, text="")
        else:
            self.orig_preview.configure(image="", text=o_msg)
        self._set_text(self.orig_info, self._format_info(original))

        # Duplicate/selected side
        sel_path = selected.path if selected else None
        d_img, d_msg = self._make_preview(sel_path)
        self._preview_dup_img = d_img
        if d_img is not None:
            self.dup_preview.configure(image=d_img, text="")
        else:
            self.dup_preview.configure(image="", text=d_msg)
        self._set_text(self.dup_info, self._format_info(selected))
    # ----------------------------- Actions -----------------------------
    def _selected_duplicate_infos(self) -> List[FileInfo]:
        selected = self.tree.selection()
        result: List[FileInfo] = []
        seen: set[str] = set()
        for iid in selected:
            path = self.item_to_path.get(iid)
            if not path:
                continue
            info = self.path_to_info.get(str(path))
            if not info:
                continue
            # Only duplicates (not originals)
            # Originals are the first child in each group; detect by value "Оригинал"
            vals = self.tree.item(iid, "values")
            if not vals or len(vals) < 1:
                continue
            if vals[0] != "Дубликат":
                continue
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            result.append(info)
        return result

    def _all_duplicate_infos(self) -> List[FileInfo]:
        result: List[FileInfo] = []
        for g in self.groups:
            result.extend(g.duplicates)
        # unique by path
        uniq: Dict[str, FileInfo] = {}
        for info in result:
            uniq[str(info.path)] = info
        return list(uniq.values())

    def delete_selected(self) -> None:
        infos = self._selected_duplicate_infos()
        if not infos:
            messagebox.showinfo("Удаление", "Выберите один или несколько элементов с типом 'Дубликат'.")
            return
        self._confirm_and_delete(infos, title="Удалить выбранные дубликаты")

    def delete_all(self) -> None:
        infos = self._all_duplicate_infos()
        if not infos:
            messagebox.showinfo("Удаление", "Нет дубликатов для удаления.")
            return
        self._confirm_and_delete(infos, title="Удалить все найденные дубликаты")

    def _confirm_and_delete(self, infos: List[FileInfo], title: str) -> None:
        # Build confirmation message (limit shown names)
        max_show = 15
        lines = [f"Будут удалены файлы ({len(infos)} шт.):", ""]
        for info in infos[:max_show]:
            lines.append(f"• {info.path}")
        if len(infos) > max_show:
            lines.append(f"... и ещё {len(infos) - max_show} файл(ов)")
        lines.append("")
        lines.append("Оригиналы/эталоны НЕ удаляются.")
        lines.append("Продолжить?")

        logger.info("Запрошено удаление %d файл(ов): %s", len(infos), title)
        ok = messagebox.askyesno(title, "\n".join(lines), icon="warning", default="no")
        if not ok:
            logger.info("Удаление отменено пользователем")
            return

        deleted = 0
        errors: List[str] = []
        for info in infos:
            p = info.path
            try:
                if p.exists():
                    p.unlink()
                deleted += 1
                logger.info("Удалён файл: %s", p)
                self._remove_duplicate_from_ui(p)
            except Exception as e:
                errors.append(f"{p}: {e}")
                logger.exception("Не удалось удалить файл: %s", p)

        # Refresh status
        remaining = sum(len(g.duplicates) for g in self.groups)
        logger.info("Удаление завершено: удалено=%d, ошибок=%d, осталось дубликатов=%d", deleted, len(errors), remaining)
        self.status_var.set(f"Удаление завершено. Удалено: {deleted}. Осталось дубликатов: {remaining}.")

        if errors:
            msg = "Некоторые файлы не удалось удалить:\n\n" + "\n".join(errors[:20])
            if len(errors) > 20:
                msg += f"\n... и ещё {len(errors) - 20}"
            messagebox.showerror("Ошибки удаления", msg)
        else:
            messagebox.showinfo("Удаление", f"Удалено файлов: {deleted}.")

        # Disable delete buttons if nothing left
        if remaining == 0:
            self.delete_sel_button.configure(state="disabled")
            self.delete_all_button.configure(state="disabled")

    def _remove_duplicate_from_ui(self, path: Path) -> None:
        key = str(path)
        iid = self.dup_item_by_path.pop(key, None)
        if iid:
            # Remove from group model
            group = self.group_by_iid.get(iid)
            if group is not None:
                group.duplicates = [d for d in group.duplicates if str(d.path) != key]
                # Update group title
                parent = self.tree.parent(iid)
                if parent:
                    # Find which group index this is by counting siblings order is not stored; rebuild title simply
                    orig = group.original
                    # Count remaining duplicates in tree under parent
                    # (tree still contains this iid until delete)
                    pass
            try:
                parent = self.tree.parent(iid)
                self.tree.delete(iid)
                # Update group title if parent exists
                if parent and parent in self.group_by_iid:
                    g = self.group_by_iid[parent]
                    # refresh title text
                    orig = g.original
                    # remaining duplicates by model
                    rem = len(g.duplicates)
                    # Try to preserve group number from current text
                    old = self.tree.item(parent, "text")
                    prefix = "Группа"
                    if old.startswith("Группа ") and ":" in old:
                        prefix = old.split(":", 1)[0]
                    self.tree.item(parent, text=f"{prefix}: {orig.path.name} ({rem} дубл.)")
                    # If no duplicates left, remove the whole group from tree
                    if rem == 0:
                        # also remove original mapping entries for children
                        for child in list(self.tree.get_children(parent)):
                            p = self.item_to_path.pop(child, None)
                            if p:
                                self.path_to_info.pop(str(p), None)
                            self.group_by_iid.pop(child, None)
                        self.tree.delete(parent)
                        self.group_by_iid.pop(parent, None)
                        # remove group from model list
                        self.groups = [gr for gr in self.groups if str(gr.original.path) != str(orig.path)]
            except Exception:
                pass

        # Clean maps
        self.item_to_path.pop(iid, None) if iid else None
        self.path_to_info.pop(key, None)

    def open_selected_folder(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Открыть папку", "Сначала выберите файл в списке.")
            return
        iid = sel[-1]
        path = self.item_to_path.get(iid)
        if path is None:
            # group node -> open original folder
            group = self.group_by_iid.get(iid)
            if group:
                path = group.original.path
            else:
                return
        folder = path.parent
        if not folder.exists():
            messagebox.showerror("Открыть папку", f"Папка не найдена:\n{folder}")
            return
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                import subprocess

                subprocess.Popen(["open", str(folder)])
            else:
                import subprocess

                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as e:
            messagebox.showerror("Открыть папку", f"Не удалось открыть папку:\n{e}")


def main() -> None:
    setup_logging()

    # Better DPI on Windows (optional)
    try:
        from ctypes import windll  # type: ignore

        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    app = DuplicateFinderApp()
    app.mainloop()


if __name__ == "__main__":
    main()
