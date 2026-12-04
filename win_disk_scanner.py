import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox

# === НАСТРОЙКИ ===
OUTPUT_DIR = "damages"
SECTORS_PER_BLOCK = 128  # Сколько секторов читать за один проход
GRID_COLS = 78
GRID_ROWS = 26

# Константы Win32 API для прямого доступа без кэширования
GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_BEGIN = 0
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class DiskScannerGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Сканер поверхности дисков и томов (Direct Win32 API)")
        self.root.geometry("920x710")
        self.root.resizable(False, False)

        self.is_scanning = False
        self.stop_event = threading.Event()
        self.targets_info = {}  # id -> {"size": int, "fs": str, "path": str, "tag": str}
        self.max_cells = GRID_COLS * GRID_ROWS
        self.cells = []
        self.scan_meta = None
        self.tooltip = None

        self._build_ui()
        self._load_targets()

    def _build_ui(self):
        top_frame = ttk.LabelFrame(self.root, text="Параметры сканирования", padding=10)
        top_frame.pack(fill="x", padx=10, pady=5)

        # Ряд 0: Переключатель режима работы
        ttk.Label(top_frame, text="Режим:").grid(row=0, column=0, sticky="w", padx=5, pady=(0, 6))
        self.mode_var = tk.StringVar(value="volume")

        mode_frame = ttk.Frame(top_frame)
        mode_frame.grid(row=0, column=1, columnspan=6, sticky="w", padx=5, pady=(0, 6))

        self.rb_volume = ttk.Radiobutton(
            mode_frame,
            text="Логический том (C:, D: и др. — с файловой системой)",
            variable=self.mode_var,
            value="volume",
            command=self._on_mode_change
        )
        self.rb_volume.pack(side="left", padx=(0, 20))

        self.rb_physical = ttk.Radiobutton(
            mode_frame,
            text="Физический диск (PhysicalDrive0, 1... — весь RAW-накопитель)",
            variable=self.mode_var,
            value="physical",
            command=self._on_mode_change
        )
        self.rb_physical.pack(side="left")

        # Ряд 1: Выбор цели и диапазон ГБ
        self.target_label = ttk.Label(top_frame, text="Том:")
        self.target_label.grid(row=1, column=0, sticky="w", padx=5)

        self.drive_combo = ttk.Combobox(top_frame, state="readonly", width=44)
        self.drive_combo.grid(row=1, column=1, padx=5)
        self.drive_combo.bind("<<ComboboxSelected>>", self._on_target_select)

        self.refresh_btn = ttk.Button(top_frame, text="Обновить", command=self._load_targets)
        self.refresh_btn.grid(row=1, column=2, padx=5)

        ttk.Label(top_frame, text="Старт (ГБ):").grid(row=1, column=3, sticky="e", padx=(15, 5))
        self.start_gb_var = tk.StringVar(value="0")
        ttk.Entry(top_frame, textvariable=self.start_gb_var, width=8).grid(row=1, column=4, padx=2)

        ttk.Label(top_frame, text="Конец (ГБ):").grid(row=1, column=5, sticky="e", padx=(10, 5))
        self.end_gb_var = tk.StringVar(value="0")
        ttk.Entry(top_frame, textvariable=self.end_gb_var, width=8).grid(row=1, column=6, padx=2)

        # Ряд 2: Порог задержки и кнопки Старт/Стоп
        ttk.Label(top_frame, text="Порог медленных блоков (мс):").grid(row=2, column=0, columnspan=2, sticky="w", padx=5, pady=(8, 0))
        self.slow_ms_var = tk.StringVar(value="150")
        ttk.Entry(top_frame, textvariable=self.slow_ms_var, width=8).grid(row=2, column=1, sticky="e", padx=5, pady=(8, 0))

        self.start_btn = ttk.Button(top_frame, text="▶ Старт", command=self.start_scan)
        self.start_btn.grid(row=2, column=4, columnspan=2, sticky="ew", padx=5, pady=(8, 0))

        self.stop_btn = ttk.Button(top_frame, text="■ Стоп", command=self.stop_scan, state="disabled")
        self.stop_btn.grid(row=2, column=6, sticky="ew", padx=5, pady=(8, 0))

        # Карта поверхности
        map_frame = ttk.LabelFrame(self.root, text="Карта поверхности (78×26)", padding=8)
        map_frame.pack(padx=10, pady=5)

        cell_size = 10
        gap = 1
        canvas_w = GRID_COLS * (cell_size + gap) + gap
        canvas_h = GRID_ROWS * (cell_size + gap) + gap

        self.canvas = tk.Canvas(map_frame, width=canvas_w, height=canvas_h, bg="#1e1e1e", highlightthickness=0)
        self.canvas.pack()
        self._init_grid(cell_size, gap)

        # Легенда
        legend_frame = ttk.Frame(map_frame)
        legend_frame.pack(fill="x", pady=(6, 0))
        legends = [
            ("#3a3a3a", "Не проверено"),
            ("#4caf50", "< 30 мс"),
            ("#8bc34a", "30–80 мс"),
            ("#ffeb3b", "80–Порог мс"),
            ("#ff9800", "> Порога (Дамп)"),
            ("#f44336", "Битый сектор (ERR)")
        ]
        for color, label in legends:
            lbl_color = tk.Label(legend_frame, bg=color, width=2, relief="solid", borderwidth=1)
            lbl_color.pack(side="left", padx=(8, 2))
            ttk.Label(legend_frame, text=label).pack(side="left", padx=(0, 6))

        # Прогресс и статистика
        prog_frame = ttk.Frame(self.root, padding=(10, 2))
        prog_frame.pack(fill="x")

        self.progress_var = tk.DoubleVar(value=0)
        self.progress_bar = ttk.Progressbar(prog_frame, variable=self.progress_var, maximum=100)
        self.progress_bar.pack(fill="x", pady=3)

        self.stats_text = tk.StringVar(value="Готов к работе. Запускайте программу от имени Администратора.")
        ttk.Label(prog_frame, textvariable=self.stats_text).pack(anchor="w")

        self.status_label = ttk.Label(prog_frame, text="Статус: Ожидание", font=("Segoe UI", 9, "bold"))
        self.status_label.pack(anchor="w")

        # Лог событий
        log_frame = ttk.LabelFrame(self.root, text="Журнал сканирования", padding=5)
        log_frame.pack(fill="both", expand=True, padx=10, pady=(5, 10))

        self.log_box = tk.Text(log_frame, height=10, state="disabled", bg="#f8f9fa", font=("Consolas", 9))
        scrollbar = ttk.Scrollbar(log_frame, command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=scrollbar.set)

        self.log_box.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    def _init_grid(self, cell_size, gap):
        self.canvas.delete("all")
        self.cells.clear()
        for r in range(GRID_ROWS):
            for c in range(GRID_COLS):
                x1 = gap + c * (cell_size + gap)
                y1 = gap + r * (cell_size + gap)
                x2 = x1 + cell_size
                y2 = y1 + cell_size
                rect = self.canvas.create_rectangle(x1, y1, x2, y2, fill="#3a3a3a", outline="")
                self.cells.append(rect)
                self._bind_cell_tooltip(rect, r * GRID_COLS + c)

    def _bind_cell_tooltip(self, rect_id, cell_index):
        def on_enter(event):
            if not self.scan_meta:
                return
            start_off, bytes_per_cell, total_end, sec_size, unit_name = self.scan_meta
            c_start = start_off + cell_index * bytes_per_cell
            if c_start >= total_end:
                return
            c_end = min(c_start + bytes_per_cell, total_end)

            gb_start, gb_end = c_start / (1024 ** 3), c_end / (1024 ** 3)
            lba_start, lba_end = c_start // sec_size, c_end // sec_size

            self.tooltip = tk.Toplevel(self.root)
            self.tooltip.wm_overrideredirect(True)
            self.tooltip.wm_geometry(f"+{event.x_root + 12}+{event.y_root + 12}")
            lbl = tk.Label(
                self.tooltip,
                text=f"Ячейка #{cell_index + 1}\nДиапазон: {gb_start:.2f} – {gb_end:.2f} ГБ\n{unit_name}: {lba_start} – {lba_end}",
                background="#ffffe0", relief="solid", borderwidth=1,
                font=("Consolas", 8), justify="left", padx=4, pady=2
            )
            lbl.pack()

        def on_leave(event):
            if self.tooltip:
                self.tooltip.destroy()
                self.tooltip = None

        self.canvas.tag_bind(rect_id, "<Enter>", on_enter)
        self.canvas.tag_bind(rect_id, "<Leave>", on_leave)

    def draw_cell(self, index, color):
        if 0 <= index < len(self.cells):
            self.root.after(0, lambda: self.canvas.itemconfig(self.cells[index], fill=color))

    def log(self, message):
        def _append():
            self.log_box.configure(state="normal")
            self.log_box.insert("end", message + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        self.root.after(0, _append)

    def _on_mode_change(self):
        if self.is_scanning:
            return
        mode = self.mode_var.get()
        self.target_label.configure(text="Том:" if mode == "volume" else "Диск:")
        self._load_targets()

    def _load_targets(self):
        """Загружает список логических томов или физических дисков в зависимости от режима."""
        self.targets_info.clear()
        items = []
        mode = self.mode_var.get()

        try:
            if mode == "volume":
                cmd = (
                    'powershell -NoProfile -Command '
                    '"Get-Volume | Where-Object { $_.DriveLetter -ne $null -and $_.Size -gt 0 } | '
                    'Select-Object DriveLetter, FileSystemLabel, FileSystem, Size | ConvertTo-Json"'
                )
                output = subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL)
                data = json.loads(output)
                if isinstance(data, dict):
                    data = [data]

                for v in sorted(data, key=lambda x: str(x["DriveLetter"])):
                    letter = str(v["DriveLetter"]).strip().upper()
                    label = v.get("FileSystemLabel") or "Локальный диск"
                    fs = v.get("FileSystem") or "RAW"
                    size_bytes = int(v.get("Size", 0))
                    size_gb = size_bytes / (1024 ** 3)
                    display = f"{letter}: ({label}) [{fs}] — {size_gb:.2f} ГБ"
                    self.targets_info[display] = {
                        "size": size_bytes,
                        "fs": fs,
                        "path": f"\\\\.\\{letter}:",
                        "tag": f"vol_{letter}",
                        "letter": letter
                    }
                    items.append(display)
            else:
                cmd = (
                    'powershell -NoProfile -Command '
                    '"Get-PhysicalDisk | Select-Object DeviceId, FriendlyName, MediaType, Size | ConvertTo-Json"'
                )
                output = subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL)
                data = json.loads(output)
                if isinstance(data, dict):
                    data = [data]

                for d in sorted(data, key=lambda x: int(x["DeviceId"])):
                    dev_id = str(d["DeviceId"]).strip()
                    name = d.get("FriendlyName") or "Physical Disk"
                    media = d.get("MediaType") or "RAW"
                    size_bytes = int(d.get("Size", 0))
                    size_gb = size_bytes / (1024 ** 3)
                    display = f"PhysicalDrive{dev_id}: {name} [{media}] — {size_gb:.2f} ГБ"
                    self.targets_info[display] = {
                        "size": size_bytes,
                        "fs": "RAW",
                        "path": f"\\\\.\\PhysicalDrive{dev_id}",
                        "tag": f"drive_{dev_id}",
                        "letter": None
                    }
                    items.append(display)
        except Exception as e:
            self.log(f"Ошибка получения списка устройств: {e}")

        self.drive_combo["values"] = items
        if items:
            self.drive_combo.current(0)
            self._on_target_select()
        else:
            self.drive_combo.set("")
            self.start_gb_var.set("0")
            self.end_gb_var.set("0")

    def _on_target_select(self, event=None):
        sel = self.drive_combo.get()
        info = self.targets_info.get(sel)
        if not info:
            return
        self.start_gb_var.set("0")
        self.end_gb_var.set(f"{info['size'] / (1024 ** 3):.2f}")

    def start_scan(self):
        if self.is_scanning:
            return

        sel = self.drive_combo.get()
        target = self.targets_info.get(sel)
        if not target:
            messagebox.showwarning("Внимание", "Выберите устройство для проверки.")
            return

        max_bytes = target["size"]

        try:
            start_gb = float(self.start_gb_var.get().replace(",", "."))
            end_gb = float(self.end_gb_var.get().replace(",", "."))
            slow_ms = float(self.slow_ms_var.get().replace(",", "."))
        except ValueError:
            messagebox.showerror("Ошибка", "Проверьте правильность числовых значений.")
            return

        start_offset = int(start_gb * (1024 ** 3))
        end_offset = min(int(end_gb * (1024 ** 3)), max_bytes)

        if end_offset <= start_offset:
            messagebox.showerror("Ошибка", "Конечное смещение должно быть больше начального.")
            return

        for rect in self.cells:
            self.canvas.itemconfig(rect, fill="#3a3a3a")
        self.progress_var.set(0)
        self.is_scanning = True
        self.stop_event.clear()

        self._set_controls_state(scanning=True)
        self.status_label.configure(text=f"Статус: Сканирование {target['path']} [{target['fs']}]...", foreground="#1565c0")

        thread = threading.Thread(
            target=self._scan_worker,
            args=(target, start_offset, end_offset, slow_ms),
            daemon=True
        )
        thread.start()

    def stop_scan(self):
        if self.is_scanning:
            self.stop_event.set()
            self.status_label.configure(text="Статус: Остановка...", foreground="#e65100")

    def _set_controls_state(self, scanning):
        state_idle = "disabled" if scanning else "normal"
        combo_state = "disabled" if scanning else "readonly"
        self.rb_volume.configure(state=state_idle)
        self.rb_physical.configure(state=state_idle)
        self.drive_combo.configure(state=combo_state)
        self.refresh_btn.configure(state=state_idle)
        self.start_btn.configure(state=state_idle)
        self.stop_btn.configure(state="normal" if scanning else "disabled")

    def _open_device(self, device_path):
        r"""Открывает логический том (\\.\C:) или физический диск (\\.\PhysicalDrive0)."""
        handle = kernel32.CreateFileW(
            device_path,
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_NO_BUFFERING,
            None
        )
        if handle == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise PermissionError(
                f"Не удалось открыть {device_path}. Код ошибки Win32: {err} (Запустите от имени Администратора!)"
            )
        return handle

    def _get_sector_size(self, handle):
        """Определяет реальный размер сектора (512 или 4096 байт)."""
        IOCTL_DISK_GET_DRIVE_GEOMETRY = 0x00070000
        geom_buf = ctypes.create_string_buffer(24)
        bytes_returned = wintypes.DWORD(0)

        res = kernel32.DeviceIoControl(
            handle,
            IOCTL_DISK_GET_DRIVE_GEOMETRY,
            None, 0,
            geom_buf, len(geom_buf),
            ctypes.byref(bytes_returned),
            None
        )
        if res and bytes_returned.value >= 24:
            sec_size = int.from_bytes(geom_buf.raw[20:24], byteorder="little")
            if sec_size in (512, 4096):
                return sec_size
        return 512

    def _find_affected_file_ntfs(self, drive_letter, byte_offset):
        """Определяет файл на NTFS по смещению битого сектора."""
        if not drive_letter:
            return None
        try:
            cluster = byte_offset // 4096
            cmd = f"fsutil volume querycluster {drive_letter}: {cluster}"
            out = subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                if "\\" in line:
                    return line.strip()
        except Exception:
            pass
        return None

    def _set_pointer(self, handle, offset):
        new_pos = ctypes.c_int64()
        res = kernel32.SetFilePointerEx(handle, ctypes.c_int64(offset), ctypes.byref(new_pos), FILE_BEGIN)
        if not res:
            raise OSError(f"Ошибка позиционирования SetFilePointerEx: {ctypes.get_last_error()}")

    def _read_bytes(self, handle, size):
        buf = ctypes.create_string_buffer(size)
        read_cnt = wintypes.DWORD(0)
        if not kernel32.ReadFile(handle, buf, size, ctypes.byref(read_cnt), None):
            raise OSError(f"ReadFile error: {ctypes.get_last_error()}")
        return buf.raw[:read_cnt.value]

    def _scan_damaged_block(self, handle, target, start_offset, block_size, sector_size, log_file):
        bad_count = 0
        recovered = bytearray()
        start_lba = start_offset // sector_size

        for s_off in range(0, block_size, sector_size):
            if self.stop_event.is_set():
                break
            pos = start_offset + s_off
            lba = pos // sector_size
            try:
                self._set_pointer(handle, pos)
                data = self._read_bytes(handle, sector_size)
                if not data:
                    break
                recovered.extend(data)
            except OSError:
                bad_count += 1
                file_hint = ""
                if target["fs"].upper() == "NTFS" and target["letter"]:
                    affected = self._find_affected_file_ntfs(target["letter"], pos)
                    if affected:
                        file_hint = f" | Затронут файл: {affected}"

                self.log(f"  [ERR] Битый сектор #{lba} (смещение {pos} байт){file_hint}")
                log_file.write(f"Sector #{lba} (offset {pos}){file_hint}\n")
                recovered.extend(b"\x00" * sector_size)

        dump_file = os.path.join(OUTPUT_DIR, f"damaged_{target['tag']}_LBA_{start_lba}.bin")
        with open(dump_file, "wb") as f:
            f.write(recovered)
        return bad_count

    def _scan_worker(self, target, start_offset, end_offset, slow_ms):
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        log_path = os.path.join(OUTPUT_DIR, f"bad_sectors_{target['tag']}.txt")

        try:
            handle = self._open_device(target["path"])
        except PermissionError as e:
            self.log(f"ОШИБКА: {e}")
            self._finish_ui("Ошибка прав доступа")
            return

        sector_size = self._get_sector_size(handle)
        block_size = sector_size * SECTORS_PER_BLOCK

        start_offset = (start_offset // sector_size) * sector_size
        end_offset = (end_offset // sector_size) * sector_size
        total_bytes = max(sector_size, end_offset - start_offset)
        bytes_per_cell = max(block_size, total_bytes // self.max_cells)

        unit_name = "Секторы тома" if target["letter"] else "LBA диска"
        self.scan_meta = (start_offset, bytes_per_cell, end_offset, sector_size, unit_name)

        self.log(
            f"Старт проверки {target['path']} [{target['fs']}] | Сектор: {sector_size} Б | "
            f"Диапазон: {start_offset / (1024 ** 3):.2f} - {end_offset / (1024 ** 3):.2f} ГБ"
        )

        offset = start_offset
        slow_count = 0
        bad_count = 0
        t_start = time.time()
        current_cell = 0
        cell_worst_color = "#4caf50"
        cell_bytes_acc = 0

        try:
            with open(log_path, "a", encoding="utf-8") as log_file:
                while offset < end_offset and not self.stop_event.is_set():
                    read_len = min(block_size, end_offset - offset)
                    read_len = (read_len // sector_size) * sector_size
                    if read_len == 0:
                        break

                    t0 = time.perf_counter()
                    try:
                        self._set_pointer(handle, offset)
                        data = self._read_bytes(handle, read_len)
                        dt_ms = (time.perf_counter() - t0) * 1000
                        if not data:
                            break

                        if dt_ms > slow_ms:
                            slow_count += 1
                            lba = offset // sector_size
                            self.log(f"[МЕДЛЕННО] Сектор #{lba} ({dt_ms:.1f} мс) -> сохранено в {OUTPUT_DIR}")
                            slow_path = os.path.join(OUTPUT_DIR, f"slow_{target['tag']}_LBA_{lba}_{int(dt_ms)}ms.bin")
                            with open(slow_path, "wb") as sf:
                                sf.write(data)
                            block_color = "#ff9800"
                        elif dt_ms > 80:
                            block_color = "#ffeb3b"
                        elif dt_ms > 30:
                            block_color = "#8bc34a"
                        else:
                            block_color = "#4caf50"

                    except OSError:
                        self.log(f"[СБОЙ] Ошибка чтения на смещении {offset}. Анализ по секторам...")
                        b_found = self._scan_damaged_block(
                            handle, target, offset, read_len, sector_size, log_file
                        )
                        bad_count += b_found
                        block_color = "#f44336"

                    priority = {"#4caf50": 1, "#8bc34a": 2, "#ffeb3b": 3, "#ff9800": 4, "#f44336": 5}
                    if priority[block_color] > priority[cell_worst_color]:
                        cell_worst_color = block_color

                    cell_bytes_acc += read_len
                    if cell_bytes_acc >= bytes_per_cell:
                        self.draw_cell(current_cell, cell_worst_color)
                        current_cell += 1
                        cell_bytes_acc = 0
                        cell_worst_color = "#4caf50"

                    offset += read_len

                    scanned = offset - start_offset
                    pct = (scanned / total_bytes) * 100
                    elapsed = max(0.1, time.time() - t_start)
                    speed_mb = (scanned / (1024 ** 2)) / elapsed
                    self.progress_var.set(pct)
                    self.stats_text.set(
                        f"Проверено: {scanned / (1024 ** 3):.2f} / {total_bytes / (1024 ** 3):.2f} ГБ ({pct:.1f}%) | "
                        f"Скорость: {speed_mb:.1f} МБ/с | Медленных: {slow_count} | Битых: {bad_count}"
                    )

                if cell_bytes_acc > 0 and current_cell < self.max_cells:
                    self.draw_cell(current_cell, cell_worst_color)

        finally:
            kernel32.CloseHandle(handle)

        status = "Остановлено пользователем" if self.stop_event.is_set() else "Сканирование завершено!"
        self.log(f"\n=== {status} Медленных: {slow_count}, Битых секторов: {bad_count} ===")
        self._finish_ui(status)

    def _finish_ui(self, status_text):
        self.is_scanning = False
        self.root.after(0, lambda: self._set_controls_state(scanning=False))
        self.root.after(0, lambda: self.status_label.configure(text=status_text, foreground="black"))


if __name__ == "__main__":
    root = tk.Tk()
    app = DiskScannerGUI(root)
    root.mainloop()
