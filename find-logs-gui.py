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
  * программа только читает журналы: ничего не удаляет и не изменяет.

Зависимости: python3 и python3-gi (GTK3) — штатные для Ubuntu; рядом должен
лежать find-logs.sh. Запуск: ./find-logs-gui.py или python3 find-logs-gui.py
"""

import os
import queue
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


class LogsWindow(Gtk.Window):
    def __init__(self) -> None:
        super().__init__(title="Поиск лог-файлов Ubuntu")
        self.set_default_size(1000, 640)
        self.events: "queue.Queue" = queue.Queue()
        self.worker = None
        self.found = 0
        self.total_size = 0
        self._stopped = False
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

        # модель: размер(байты), время(сек), размер(текст), дата(текст), путь
        self.store = Gtk.TreeStore(int, int, str, str, str)
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.set_headers_clickable(True)
        for title, text_col, sort_col in (
            ("Размер", 2, 0), ("Изменён", 3, 1), ("Журнал", 4, 4),
        ):
            col = Gtk.TreeViewColumn(title)
            cell = Gtk.CellRendererText(ellipsize=3 if text_col == 4 else 0)
            col.pack_start(cell, True)
            col.add_attribute(cell, "text", text_col)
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
                self.store.append(None, [size_i, epoch_i, human_size(size_i), mtime, path])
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
    window = LogsWindow()
    window.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
