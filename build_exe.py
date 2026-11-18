"""
Скрипт для автоматической сборки исполняемого файла DeluxBatteryMonitor.exe через PyInstaller.
"""

import os
import subprocess
import sys


def build():
    print("[Build] Завершение старых процессов DeluxBatteryMonitor.exe (если запущены)...")
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/IM", "DeluxBatteryMonitor.exe"],
            capture_output=True,
        )

    base_dir = os.path.dirname(os.path.abspath(__file__))
    main_py = os.path.join(base_dir, "main.py")
    icon_path = os.path.join(base_dir, "assets", "icon.ico")
    assets_data = f"{os.path.join(base_dir, 'assets')};assets"
    version_file = os.path.join(base_dir, "version_info.txt")

    pyinstaller_cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconsole",
        "--onefile",
        "--clean",
        "--name",
        "DeluxBatteryMonitor",
        "--icon",
        icon_path,
        "--add-data",
        assets_data,
        "--collect-all",
        "customtkinter",
    ]

    if os.path.exists(version_file):
        pyinstaller_cmd.extend(["--version-file", version_file])

    pyinstaller_cmd.append(main_py)

    print("[Build] Запуск сборки PyInstaller...")
    print(" ".join(pyinstaller_cmd))
    res = subprocess.run(pyinstaller_cmd)
    if res.returncode == 0:
        print("\n[Build] Сборка успешно завершена! Файл создан в dist/DeluxBatteryMonitor.exe")
    else:
        print(f"\n[Build] Ошибка при сборке (код {res.returncode})")
        sys.exit(res.returncode)


if __name__ == "__main__":
    build()
