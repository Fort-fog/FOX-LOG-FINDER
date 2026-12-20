#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
find-logs-gui.py — графический интерфейс поиска лог-файлов (Ubuntu, GTK3).

Надстройка над консольной утилитой find-logs.sh: весь поиск выполняет тот же
скрипт (режим --stream), поэтому логика поиска одна для CLI и GUI.

Возможности:
  * поиск с показом хода: какой каталог сканируется, сколько найдено;
  * фильтры: минимальный размер, «за последние N дней», дополнительные пути,
    показ служебных журналов БД, только системные каталоги;
  * сортировка по клику на заголовок столбца (размер / дата / имя);
  * открытие журнала в стандартном приложении, его каталога — в файловом
    менеджере, копирование пути, сохранение отчёта в файл;
  * мониторинг роста журналов: каждые 3 секунды видно, какие приложения
    активно пишут на диск (без перезапуска поиска);
  * поиск ошибок и любого текста внутри журналов (grep) — результаты в
    отдельном окне, двойной клик открывает журнал;
  * наблюдение за появлением новых записей: живой tail -F выбранного журнала
    с подсветкой строк, похожих на ошибки;
  * программа только читает журналы: ничего не удаляет и не изменяет.

Зависимости: python3 и python3-gi (GTK3) — штатные для Ubuntu; рядом должен
лежать find-logs.sh. Запуск: ./find-logs-gui.py или python3 find-logs-gui.py
"""

import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib  # noqa: E402

SCRIPT = Path(__file__).resolve().with_name("find-logs.sh")


def human_size(num_bytes: int) -> str:
    """Байты -> «12.3 МБ» и т.п."""
    value = float(num_bytes)
    for unit in (" B", " КБ", " МБ", " ГБ", " ТБ"):
        if value < 1024 or unit == " ТБ":
            if unit == " B":
                return f"{int(value)} B"
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{num_bytes} B"


class SearchWorker(threading.Thread):
    """Запускает find-logs.sh --stream и складывает результаты в очередь."""

    def __init__(self, argv: list, events: "queue.Queue"):
        super().__init__(daemon=True)
        self.argv = argv
        self.events = events
        self.proc = None

    def run(self) -> None:
        try:
            self.proc = subprocess.Popen(
                self.argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,  # чтобы остановить всё деревом
            )
        except OSError as exc:
            self.events.put(("error", f"Не удалось запустить поиск: {exc}"))
            self.events.put(("finished", -1))
            return

        for line in self.proc.stdout:  # type: ignore[union-attr]
            line = line.rstrip("\n")
            if not line:
                continue
            if line.startswith("#ROOT\t"):
                self.events.put(("root", line.split("\t", 1)[1]))
            elif line.startswith("#DONE\t"):
                self.events.put(("done", line.split("\t", 1)[1]))
            elif line.startswith("#"):
                continue  # прочие служебные строки
            else:
                parts = line.split("\t")
                if len(parts) == 4:
                    self.events.put(("file", *parts))

        err = self.proc.stderr.read() if self.proc.stderr else ""
        code = self.proc.wait()
        if code != 0 and err.strip():
            self.events.put(("error", err.strip().splitlines()[-1]))
        self.events.put(("finished", code))

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()


class GrepWorker(threading.Thread):
    """grep -inE по файлам из таблицы (партиями по 100); результаты в очередь.

    Формат строки grep с -Z --null: «путь\\0номер_строки:содержимое» —
    разбор безопасен даже для путей с двоеточиями.
    """

    CHUNK = 100
    MAX_HITS = 5000

    def __init__(self, pattern: str, paths: list, events: "queue.Queue"):
        super().__init__(daemon=True)
        self.pattern = pattern
        self.paths = paths
        self.events = events
        self.proc = None

    def run(self) -> None:
        hits = 0
        capped = False
        try:
            for start in range(0, len(self.paths), self.CHUNK):
                chunk = self.paths[start:start + self.CHUNK]
                self.proc = subprocess.Popen(
                    ["grep", "-n", "-I", "-i", "-E", "-Z", "--null",
                     self.pattern, "--", *chunk],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    start_new_session=True)
                for raw in self.proc.stdout:  # type: ignore[union-attr]
                    path_b, sep, rest = raw.partition(b"\0")
                    if not sep:
                        continue
                    lineno_b, _, content_b = rest.partition(b":")
                    self.events.put((
                        "hit",
                        path_b.decode("utf-8", errors="replace"),
                        lineno_b.decode("utf-8", errors="replace"),
                        content_b.rstrip(b"\n").decode("utf-8", errors="replace"),
                    ))
                    hits += 1
                    if hits >= self.MAX_HITS:
                        capped = True
                        break
                if self.proc is not None:
                    self.proc.wait()
                if capped:
                    break
        except OSError as exc:
            self.events.put(("error", f"Не удалось запустить grep: {exc}"))
        self.events.put(("grep_done", hits, capped))

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()


class SearchResultsWindow(Gtk.Window):
    """Окно результатов поиска текста внутри журналов."""

    def __init__(self, parent, events: "queue.Queue", pattern: str):
        super().__init__(title=f"Поиск в журналах: {pattern}")
        self.set_default_size(950, 520)
        self.parent = parent
        self.events = events
        self.hits = 0
        self.worker = None  # заполняется снаружи, для остановки при закрытии

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(10)
        box.set_margin_end(10)
        self.add(box)

        top = Gtk.Box(spacing=6)
        box.pack_start(top, False, False, 0)
        self.label = Gtk.Label(label="Идёт поиск…", halign=Gtk.Align.START)
        top.pack_start(self.label, True, True, 0)
        btn_copy = Gtk.Button(label="Копировать всё")
        btn_copy.set_tooltip_text("Скопировать все совпадения в формате путь:строка:текст")
        btn_copy.connect("clicked", self.on_copy)
        top.pack_start(btn_copy, False, False, 0)
        btn_close = Gtk.Button(label="Закрыть")
        btn_close.connect("clicked", lambda *_: self.destroy())
        top.pack_start(btn_close, False, False, 0)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        box.pack_start(scrolled, True, True, 0)

        self.store = Gtk.TreeStore(str, str, str)  # файл, строка, найдено
        tree = Gtk.TreeView(model=self.store)
        for title, col in (("Файл", 0), ("Строка", 1), ("Найдено", 2)):
            c = Gtk.TreeViewColumn(title)
            cell = Gtk.CellRendererText(ellipsize=3 if col == 2 else 0)
            c.pack_start(cell, True)
            c.add_attribute(cell, "text", col)
            tree.append_column(c)
        tree.connect("row-activated", self.on_open)
        scrolled.add(tree)
        GLib.timeout_add(100, self._poll)

    def _poll(self) -> bool:
        try:
            while True:
                kind, *payload = self.events.get_nowait()
                if kind == "hit":
                    self.store.append(None, list(payload))
                    self.hits += 1
                elif kind == "grep_done":
                    hits, capped = payload
                    text = f"Найдено совпадений: {hits}"
                    if capped:
                        text += f" (достигнут предел {GrepWorker.MAX_HITS})"
                    self.label.set_text(text)
                    self.parent.set_status(text)
                elif kind == "error":
                    self.label.set_text(f"Ошибка: {payload[0]}")
        except queue.Empty:
            pass
        return True

    def on_copy(self, _btn) -> None:
        lines = [f"{row[0]}:{row[1]}:{row[2]}" for row in self.store]
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text("\n".join(lines), -1)
        self.label.set_text(f"Скопировано строк: {len(lines)}")

    def on_open(self, _tree, path, _column) -> None:
        it = self.store.get_iter(path)
        if it is None:
            return
        file_path = self.store[it][0]
        opener = shutil.which("xdg-open") or shutil.which("gio")
        if opener is None:
            return
        try:
            if opener.endswith("gio"):
                subprocess.Popen([opener, "open", file_path])
            else:
                subprocess.Popen([opener, file_path])
        except OSError:
            pass


class FollowWindow(Gtk.Window):
    """Живой поток записей журнала (tail -F) с подсветкой ошибок."""

    ERROR_RE = re.compile(r"error|critical|fatal|fail(ed|ure)?", re.IGNORECASE)
    MAX_LINES = 5000
    TRIM_TO = 2500

    def __init__(self, parent, path: str):
        super().__init__(title=f"Слежение: {Path(path).name}")
        self.set_default_size(900, 520)
        self.path = path
        self.proc = None
        self.lines: "queue.Queue" = queue.Queue()
        self._closed = False

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(10)
        box.set_margin_end(10)
        self.add(box)

        top = Gtk.Box(spacing=6)
        box.pack_start(top, False, False, 0)
        name = Gtk.Label(label=Path(path).name, halign=Gtk.Align.START)
        name.set_tooltip_text(path)
        top.pack_start(name, False, False, 0)
        self.check_highlight = Gtk.CheckButton(label="Подсветка ошибок")
        self.check_highlight.set_active(True)
        self.check_highlight.set_tooltip_text(
            "Строки, похожие на ошибки (error/critical/fatal/failed), — красным")
        top.pack_start(self.check_highlight, False, False, 0)
        self.btn_stop = Gtk.Button(label="Остановить")
        self.btn_stop.connect("clicked", self.on_stop)
        top.pack_start(self.btn_stop, False, False, 0)

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_vexpand(True)
        box.pack_start(self.scrolled, True, True, 0)

        self.text = Gtk.TextView(editable=False, cursor_visible=False,
                                 wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.scrolled.add(self.text)
        self.tag_err = self.text.get_buffer().create_tag()
        self.tag_err.set_property("foreground", "#cc0000")
        self.tag_err.set_property("weight", 700)

        try:
            self.proc = subprocess.Popen(
                ["tail", "-n", "50", "-F", "--", path],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                start_new_session=True)
        except OSError as exc:
            self.text.get_buffer().set_text(f"Не удалось запустить tail: {exc}")
            return
        threading.Thread(target=self._read, daemon=True).start()
        GLib.timeout_add(200, self._flush)
        self.connect("destroy", self.on_destroy)

    def _read(self) -> None:
        if self.proc is None or self.proc.stdout is None:
            return
        for raw in self.proc.stdout:
            self.lines.put(raw.decode("utf-8", errors="replace").rstrip("\n"))
        self.lines.put(None)  # конец потока

    def _flush(self) -> bool:
        if self._closed or self.proc is None:
            return False
        buf = self.text.get_buffer()
        batch = 0
        while batch < 500:
            try:
                line = self.lines.get_nowait()
            except queue.Empty:
                break
            if line is None:
                self.btn_stop.set_sensitive(False)
                continue
            end = buf.get_end_iter()
            if self.check_highlight.get_active() and self.ERROR_RE.search(line):
                buf.insert_with_tags(end, line + "\n", self.tag_err)
            else:
                buf.insert(end, line + "\n")
            batch += 1
        if buf.get_line_count() > self.MAX_LINES:
            buf.delete(buf.get_start_iter(), buf.get_iter_at_line(self.TRIM_TO))
        if batch:
            adj = self.scrolled.get_vadjustment()
            adj.set_value(adj.get_upper() - adj.get_page_size())
        return True

    def on_stop(self, _btn) -> None:
        self._kill_proc()
        self.btn_stop.set_sensitive(False)
        self.set_title(f"Слежение остановлено: {Path(self.path).name}")

    def on_destroy(self, _win) -> None:
        self._closed = True
        self._kill_proc()

    def _kill_proc(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()


class LogsWindow(Gtk.Window):
    def __init__(self) -> None:
        super().__init__(title="Поиск лог-файлов Ubuntu")
        self.set_default_size(1000, 640)
        self.events: "queue.Queue" = queue.Queue()
        self.worker = None
        self.found = 0
        self.total_size = 0
        self._stopped = False
        self._mon_prev: dict = {}
        self._mon_timer = None
        self.search_window = None
        self.grep_worker = None
        self.follow_window = None
        self._build_ui()
        self.connect("destroy", Gtk.main_quit)
        GLib.timeout_add(100, self._poll_events)

    # ---------- построение интерфейса ----------
    def _build_ui(self) -> None:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.set_margin_top(8)
        outer.set_margin_bottom(8)
        outer.set_margin_start(10)
        outer.set_margin_end(10)
        self.add(outer)

        # фильтры
        grid = Gtk.Grid(row_spacing=6, column_spacing=8)
        outer.pack_start(grid, False, False, 0)

        grid.attach(Gtk.Label(label="Доп. пути (через запятую):", halign=Gtk.Align.START), 0, 0, 1, 1)
        self.entry_paths = Gtk.Entry(hexpand=True)
        self.entry_paths.set_placeholder_text("/opt/myapp, /srv/app/logs")
        grid.attach(self.entry_paths, 1, 0, 3, 1)

        grid.attach(Gtk.Label(label="Мин. размер:", halign=Gtk.Align.START), 0, 1, 1, 1)
        self.entry_size = Gtk.Entry()
        self.entry_size.set_placeholder_text("100K, 1.5M, 2G…")
        grid.attach(self.entry_size, 1, 1, 1, 1)

        grid.attach(Gtk.Label(label="За дней:", halign=Gtk.Align.START), 2, 1, 1, 1)
        self.spin_days = Gtk.SpinButton.new_with_range(0, 3650, 1)
        self.spin_days.set_value(0)
        self.spin_days.set_tooltip_text("0 — искать во всех файлах")
        grid.attach(self.spin_days, 3, 1, 1, 1)

        self.check_db = Gtk.CheckButton(label="Показывать журналы БД")
        self.check_db.set_tooltip_text(
            "Служебные LevelDB-файлы вида 000003.log (профили браузеров и т.п.)")
        grid.attach(self.check_db, 0, 2, 2, 1)
        self.check_sys = Gtk.CheckButton(label="Только системные каталоги")
        self.check_sys.set_tooltip_text("Не искать в домашнем каталоге (быстрее)")
        grid.attach(self.check_sys, 2, 2, 2, 1)

        # кнопки
        buttons = Gtk.Box(spacing=6)
        outer.pack_start(buttons, False, False, 0)
        self.btn_start = Gtk.Button(label="Начать поиск")
        self.btn_start.get_style_context().add_class("suggested-action")
        self.btn_start.connect("clicked", self.on_start)
        self.btn_stop = Gtk.Button(label="Остановить")
        self.btn_stop.set_sensitive(False)
        self.btn_stop.connect("clicked", self.on_stop)
        buttons.pack_start(self.btn_start, False, False, 0)
        buttons.pack_start(self.btn_stop, False, False, 0)
        buttons.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 0)

        self.btn_open = Gtk.Button(label="Открыть журнал")
        self.btn_open.connect("clicked", lambda *_: self.open_selected(is_dir=False))
        self.btn_dir = Gtk.Button(label="Открыть каталог")
        self.btn_dir.connect("clicked", lambda *_: self.open_selected(is_dir=True))
        self.btn_copy = Gtk.Button(label="Копировать путь")
        self.btn_copy.connect("clicked", lambda *_: self.copy_path())
        self.btn_save = Gtk.Button(label="Сохранить отчёт…")
        self.btn_save.connect("clicked", self.on_save_report)
        self.btn_help = Gtk.Button(label="Справка")
        self.btn_help.connect("clicked", self.on_help)
        for b in (self.btn_open, self.btn_dir, self.btn_copy, self.btn_save, self.btn_help):
            buttons.pack_start(b, False, False, 0)

        # поиск внутри журналов, мониторинг роста и слежение
        tools = Gtk.Box(spacing=6)
        outer.pack_start(tools, False, False, 0)
        tools.pack_start(Gtk.Label(label="Поиск в журналах:"), False, False, 0)
        self.entry_search = Gtk.Entry(hexpand=True)
        self.entry_search.set_placeholder_text(
            "шаблон ERE, например: error|critical|failed")
        self.entry_search.set_tooltip_text(
            "Искать текст внутри найденных журналов (регистр не учитывается)")
        self.entry_search.connect("activate", self.on_search_logs)
        tools.pack_start(self.entry_search, True, True, 0)
        self.btn_search = Gtk.Button(label="Искать ошибки")
        self.btn_search.set_tooltip_text(
            "grep по всем файлам из таблицы; результаты — в отдельном окне")
        self.btn_search.connect("clicked", self.on_search_logs)
        tools.pack_start(self.btn_search, False, False, 0)
        self.check_monitor = Gtk.CheckButton(label="Мониторинг роста")
        self.check_monitor.set_tooltip_text(
            "Обновлять размеры каждые 3 секунды и показывать, какие журналы активно растут")
        self.check_monitor.connect("toggled", self.on_monitor_toggled)
        tools.pack_start(self.check_monitor, False, False, 0)
        self.btn_follow = Gtk.Button(label="Следить за выбранным")
        self.btn_follow.set_tooltip_text(
            "Живой поток записей выбранного журнала (tail -F) с подсветкой ошибок")
        self.btn_follow.connect("clicked", self.on_follow_selected)
        tools.pack_start(self.btn_follow, False, False, 0)

        # прогресс
        self.progress = Gtk.ProgressBar(show_text=True, text="Ожидание запуска")
        outer.pack_start(self.progress, False, False, 0)
        self.label_status = Gtk.Label(label="Готов к работе", halign=Gtk.Align.START)
        outer.pack_start(self.label_status, False, False, 0)

        # таблица результатов
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        outer.pack_start(scrolled, True, True, 0)

        # модель: размер(байты), время(сек), размер(текст), дата(текст), путь, рост
        self.store = Gtk.TreeStore(int, int, str, str, str, str)
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.set_headers_clickable(True)
        for title, text_col, sort_col in (
            ("Размер", 2, 0), ("Изменён", 3, 1), ("Журнал", 4, 4),
            ("Рост", 5, None),
        ):
            col = Gtk.TreeViewColumn(title)
            cell = Gtk.CellRendererText(ellipsize=3 if text_col == 4 else 0)
            col.pack_start(cell, True)
            col.add_attribute(cell, "text", text_col)
            if sort_col is not None:
                col.set_sort_column_id(sort_col)
            self.tree.append_column(col)
        scrolled.add(self.tree)

        self.tree.connect("row-activated", lambda *_a: self.open_selected(is_dir=False))
        self.tree.connect("button-press-event", self.on_button_press)

        # контекстное меню
        self.menu = Gtk.Menu()
        for label, handler in (
            ("Открыть журнал", lambda *_a: self.open_selected(is_dir=False)),
            ("Открыть каталог", lambda *_a: self.open_selected(is_dir=True)),
            ("Копировать путь", lambda *_a: self.copy_path()),
        ):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", handler)
            self.menu.append(item)
        self.menu.show_all()

    # ---------- обработка очереди событий из фонового потока ----------
    def _poll_events(self) -> bool:
        batch = []
        try:
            while True:
                batch.append(self.events.get_nowait())
        except queue.Empty:
            pass
        if not batch:
            return True

        for kind, *payload in batch:
            if kind == "root":
                self.progress.set_fraction(0.0)
                self.progress.pulse()
                self.progress.set_text(f"Сканирую: {payload[0]}")
                self.label_status.set_text(
                    f"Сканирую {payload[0]}… найдено: {self.found}")
            elif kind == "file":
                size, epoch, path, mtime = payload
                try:
                    size_i = int(size)
                    epoch_i = int(float(epoch))
                except ValueError:
                    continue
                self.store.append(None, [size_i, epoch_i, human_size(size_i), mtime, path, ""])
                self.found += 1
                self.total_size += size_i
            elif kind == "done":
                self.progress.set_fraction(1.0)
                self.progress.set_text("Поиск завершён")
            elif kind == "error":
                self.show_error(payload[0])
            elif kind == "finished":
                self.worker = None
                self.btn_start.set_sensitive(True)
                self.btn_stop.set_sensitive(False)
                if not self._stopped:
                    self.label_status.set_text(
                        f"Найдено файлов: {self.found}, "
                        f"суммарный размер: {human_size(self.total_size)}")
        if self.worker is not None:
            self.progress.pulse()
        return True

    # ---------- запуск/остановка поиска ----------
    def on_start(self, _btn) -> None:
        if not SCRIPT.is_file():
            self.show_error(f"Не найден скрипт поиска рядом с интерфейсом: {SCRIPT}")
            return
        argv = [str(SCRIPT), "--stream"]
        size = self.entry_size.get_text().strip()
        if size:
            argv += ["-s", size]
        days = int(self.spin_days.get_value())
        if days > 0:
            argv += ["-d", str(days)]
        if self.check_db.get_active():
            argv.append("--include-db-journals")
        if self.check_sys.get_active():
            argv.append("--no-home")
        for part in (x.strip() for x in self.entry_paths.get_text().split(",")):
            if part:
                argv += ["-p", part]

        self.store.clear()
        self.found = 0
        self.total_size = 0
        self._stopped = False
        self._mon_prev = {}
        self.label_status.set_text("Поиск запущен…")
        self.progress.set_text("Запуск поиска…")
        self.progress.pulse()
        self.btn_start.set_sensitive(False)
        self.btn_stop.set_sensitive(True)

        self.worker = SearchWorker(argv, self.events)
        self.worker.start()

    def on_stop(self, _btn) -> None:
        self._stopped = True
        self.progress.set_text("Остановлено")
        self.label_status.set_text(
            f"Поиск остановлен. Найдено файлов: {self.found}")
        if self.worker is not None:
            self.worker.stop()

    # ---------- поиск в журналах, мониторинг, слежение ----------
    def set_status(self, text: str) -> None:
        self.label_status.set_text(text)

    def on_search_logs(self, _btn) -> None:
        pattern = self.entry_search.get_text().strip()
        if not pattern:
            self.label_status.set_text(
                "Введите шаблон поиска, например: error|critical|failed")
            return
        paths = [row[4] for row in self.store]
        if not paths:
            self.label_status.set_text(
                "Таблица пуста — сначала выполните поиск журналов")
            return
        if self.search_window is not None:
            self.search_window.destroy()
        self.search_events: "queue.Queue" = queue.Queue()
        self.search_window = SearchResultsWindow(self, self.search_events, pattern)
        self.grep_worker = GrepWorker(pattern, paths, self.search_events)
        self.search_window.worker = self.grep_worker
        self.search_window.connect("destroy", self._search_window_closed)
        self.search_window.show_all()
        self.grep_worker.start()
        self.label_status.set_text(
            f"Идёт поиск «{pattern}» в {len(paths)} файл(ах)…")

    def _search_window_closed(self, _win) -> None:
        if self.grep_worker is not None:
            self.grep_worker.stop()
            self.grep_worker = None
        self.search_window = None

    def on_monitor_toggled(self, check) -> None:
        self._mon_prev = {}
        if check.get_active():
            self._mon_timer = GLib.timeout_add_seconds(3, self._monitor_tick)
            self.label_status.set_text("Мониторинг роста включён (обновление каждые 3 с)")
        else:
            if self._mon_timer:
                GLib.source_remove(self._mon_timer)
                self._mon_timer = None
            it = self.store.get_iter_first()
            while it is not None:
                self.store.set_value(it, 5, "")
                it = self.store.iter_next(it)
            self.label_status.set_text("Мониторинг выключен")

    def _monitor_tick(self) -> bool:
        model = self.store
        active = 0
        total = 0
        it = model.get_iter_first()
        while it is not None:
            total += 1
            path = model[it][4]
            try:
                st = os.stat(path)
            except OSError:
                model.set_value(it, 5, "исчез")
                self._mon_prev.pop(path, None)
                it = model.iter_next(it)
                continue
            prev = self._mon_prev.get(path)
            model.set_value(it, 0, st.st_size)
            model.set_value(it, 2, human_size(st.st_size))
            model.set_value(it, 1, int(st.st_mtime))
            model.set_value(it, 3, datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"))
            if prev is None:
                delta = "новый"
            elif st.st_size > prev:
                delta = "+" + human_size(st.st_size - prev)
                active += 1
            elif st.st_size < prev:
                delta = "изменён"
            else:
                delta = ""
            model.set_value(it, 5, delta)
            self._mon_prev[path] = st.st_size
            it = model.iter_next(it)
        self.label_status.set_text(
            f"Мониторинг: активно пишут {active} из {total} журнал(ов)")
        return True

    def on_follow_selected(self, _btn) -> None:
        path = self.selected_path()
        if path is None:
            return
        if not os.path.exists(path):
            self.show_error(f"Файл уже не существует: {path}")
            return
        if self.follow_window is not None:
            self.follow_window.present()
            return
        self.follow_window = FollowWindow(self, path)
        self.follow_window.connect("destroy", self._follow_destroyed)
        self.follow_window.show_all()

    def _follow_destroyed(self, _win) -> None:
        self.follow_window = None

    # ---------- операции с выбранным журналом ----------
    def selected_path(self):
        model, it = self.tree.get_selection().get_selected()
        if it is None:
            self.label_status.set_text("Сначала выберите журнал в списке")
            return None
        return model[it][4]

    def open_selected(self, is_dir: bool) -> None:
        path = self.selected_path()
        if path is None:
            return
        target = str(Path(path).parent) if is_dir else path
        if not os.path.exists(target):
            self.show_error(f"Файл или каталог уже не существует: {target}")
            return
        opener = shutil.which("xdg-open") or shutil.which("gio")
        if opener is None:
            self.show_error("Не найдено приложение для открытия файлов (xdg-open)")
            return
        try:
            subprocess.Popen([opener, "open" if opener.endswith("gio") else target,
                              target] if opener.endswith("gio") else [opener, target])
        except OSError as exc:
            self.show_error(f"Не удалось открыть: {exc}")

    def copy_path(self) -> None:
        path = self.selected_path()
        if path is None:
            return
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(path, -1)
        self.label_status.set_text(f"Путь скопирован: {path}")

    def on_button_press(self, _tree, event):
        if event.button == 3:
            res = self.tree.get_path_at_pos(int(event.x), int(event.y))
            if res:
                self.tree.get_selection().select_path(res[0])
            self.menu.popup_at_pointer(event)
            return True
        return False

    # ---------- отчёт и справка ----------
    def on_save_report(self, _btn) -> None:
        dialog = Gtk.FileChooserDialog(
            title="Сохранить отчёт", parent=self,
            action=Gtk.FileChooserAction.SAVE)
        dialog.add_buttons(
            "Отмена", Gtk.ResponseType.CANCEL,
            "Сохранить", Gtk.ResponseType.OK)
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_name("logs-report.txt")
        if dialog.run() == Gtk.ResponseType.OK:
            filename = dialog.get_filename()
            dialog.destroy()
            try:
                with open(filename, "w", encoding="utf-8") as fh:
                    fh.write(f"# Отчёт find-logs-gui — {datetime.now():%Y-%m-%d %H:%M:%S}\n")
                    fh.write(f"# Найдено: {self.found} файл(ов), "
                             f"суммарный размер: {human_size(self.total_size)}\n")
                    fh.write(f"{'РАЗМЕР':<10} {'ИЗМЕНЁН':<17} ПУТЬ\n")
                    for row in self.store:
                        fh.write(f"{row[2]:<10} {row[3]:<17} {row[4]}\n")
            except OSError as exc:
                self.show_error(f"Не удалось сохранить отчёт: {exc}")
                return
            self.label_status.set_text(f"Отчёт сохранён: {filename}")
        else:
            dialog.destroy()

    def on_help(self, _btn) -> None:
        dialog = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK,
            text="Поиск лог-файлов Ubuntu")
        dialog.format_secondary_text(
            "Графический интерфейс к find-logs.sh: поиск во всех стандартных\n"
            "каталогах системы и пользователя.\n\n"
            "• «Начать поиск» — ход поиска виден на полосе прогресса.\n"
            "• «Доп. пути» — дополнительные каталоги через запятую.\n"
            "• «Мин. размер» / «За дней» — фильтры (например, 100K и 30).\n"
            "• Клик по заголовку столбца — сортировка; двойной клик по строке —\n"
            "  открыть журнал; правая кнопка мыши — меню действий.\n"
            "• «Сохранить отчёт…» — выгрузить список в текстовый файл.\n\n"
            "• «Искать ошибки» — искать текст (регексп ERE, регистр не важен)\n"
            "  внутри всех журналов из таблицы; результаты — в отдельном окне,\n"
            "  двойной клик по совпадению открывает журнал.\n"
            "• «Мониторинг роста» —live-обновление размеров: видно, какие\n"
            "  приложения активно пишут на диск (столбец «Рост»).\n"
            "• «Следить за выбранным» — новые записи журнала в реальном\n"
            "  времени; строки с ошибками подсвечиваются красным.\n\n"
            "Безопасность: программа только читает журналы, ничего не удаляет\n"
            "и не изменяет. Журналы открываются внешними приложениями для\n"
            "просмотра.")
        dialog.run()
        dialog.destroy()

    def show_error(self, message: str) -> None:
        dialog = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK,
            text="Ошибка")
        dialog.format_secondary_text(message)
        dialog.run()
        dialog.destroy()


def main() -> None:
    # моноширинный шрифт для текста в окнах слежения
    css = Gtk.CssProvider()
    css.load_from_data(b"textview { font-family: monospace; font-size: 10pt; }")
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), css,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    window = LogsWindow()
    window.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
