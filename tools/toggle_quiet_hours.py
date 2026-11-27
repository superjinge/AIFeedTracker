#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
推送静默时段配置工具

运行: uv run python tools/toggle_quiet_hours.py
"""

import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


def _line_sets_key(line: str, key: str) -> bool:
    """匹配 `KEY=` 或注释形式 `# KEY=` / `#KEY=`。"""
    stripped = line.strip()
    if stripped.startswith("#"):
        stripped = stripped[1:].strip()
    return stripped.startswith(f"{key}=")


def _env_path(env_file=None):
    if env_file is None:
        return project_root / ".env"
    return Path(env_file)


def read_env_file(env_file=None):
    """读取 .env 文件内容"""
    path = _env_path(env_file)
    if not path.exists():
        if env_file is None:
            print("❌ 未找到 .env 文件")
            print("   请先复制 env.example 为 .env")
        return None

    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def write_env_file(content, env_file=None):
    """写入 .env 文件"""
    path = _env_path(env_file)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def get_current_config(env_file=None):
    """获取当前静默时段配置"""
    content = read_env_file(env_file)
    if not content:
        return None

    config = {
        "enabled": False,
        "start": "00:00",
        "end": "07:00",
    }

    for line in content.split("\n"):
        line = line.strip()
        if line.startswith("ENABLE_QUIET_HOURS="):
            value = line.split("=", 1)[1].strip()
            config["enabled"] = value.lower() == "true"
        elif line.startswith("QUIET_START_TIME="):
            config["start"] = line.split("=", 1)[1].strip()
        elif line.startswith("QUIET_END_TIME="):
            config["end"] = line.split("=", 1)[1].strip()

    return config


def update_env_config(enable=None, start=None, end=None, env_file=None):
    """更新 .env 文件中的静默时段配置"""
    content = read_env_file(env_file)
    if content is None:
        return False

    lines = content.split("\n")
    updated_lines = []
    found = {
        "ENABLE_QUIET_HOURS": False,
        "QUIET_START_TIME": False,
        "QUIET_END_TIME": False,
    }

    for line in lines:
        if _line_sets_key(line, "ENABLE_QUIET_HOURS"):
            found["ENABLE_QUIET_HOURS"] = True
            if enable is not None:
                updated_lines.append(f"ENABLE_QUIET_HOURS={str(enable).lower()}")
            else:
                updated_lines.append(line)
        elif _line_sets_key(line, "QUIET_START_TIME"):
            found["QUIET_START_TIME"] = True
            if start is not None:
                updated_lines.append(f"QUIET_START_TIME={start}")
            else:
                updated_lines.append(line)
        elif _line_sets_key(line, "QUIET_END_TIME"):
            found["QUIET_END_TIME"] = True
            if end is not None:
                updated_lines.append(f"QUIET_END_TIME={end}")
            else:
                updated_lines.append(line)
        else:
            updated_lines.append(line)

    extras = []
    if enable is not None and not found["ENABLE_QUIET_HOURS"]:
        extras.append(f"ENABLE_QUIET_HOURS={str(enable).lower()}")
    if start is not None and not found["QUIET_START_TIME"]:
        extras.append(f"QUIET_START_TIME={start}")
    if end is not None and not found["QUIET_END_TIME"]:
        extras.append(f"QUIET_END_TIME={end}")
    if extras:
        updated_lines.extend(["", "# 推送静默时段", *extras])

    write_env_file("\n".join(updated_lines), env_file)
    return True


def show_current_status():
    """显示当前配置状态"""
    config = get_current_config()
    if not config:
        return

    print("\n" + "=" * 60)
    print("当前推送静默时段配置")
    print("=" * 60)

    status = "✅ 已启用" if config["enabled"] else "❌ 未启用"
    print(f"\n状态: {status}")
    print(f"开始时间: {config['start']}")
    print(f"结束时间: {config['end']}")

    if config["enabled"]:
        print(f"\n监控将在 {config['start']} - {config['end']} 期间暂停")
    else:
        print("\n监控将持续运行，不会暂停")

    print("=" * 60 + "\n")


def main_menu():
    """主菜单"""
    while True:
        print("\n" + "=" * 60)
        print("推送静默时段配置工具")
        print("=" * 60)

        config = get_current_config()
        if config:
            status = "✅ 已启用" if config["enabled"] else "❌ 未启用"
            print(f"\n当前状态: {status}")
            if config["enabled"]:
                print(f"静默时段: {config['start']} - {config['end']}")

        print("\n请选择操作:")
        print("  1. 启用静默时段")
        print("  2. 禁用静默时段")
        print("  3. 修改静默时段时间")
        print("  4. 查看当前配置")
        print("  5. 快速配置（夜间休息 00:00-07:00）")
        print("  6. 快速配置（午休 12:00-14:00）")
        print("  7. 快速配置（跨天 22:00-07:00）")
        print("  0. 退出")

        choice = input("\n请输入选项 (0-7): ").strip()

        if choice == "1":
            if update_env_config(enable=True):
                print("\n✅ 静默时段已启用")
                print("   请重启监控服务使配置生效")
        elif choice == "2":
            if update_env_config(enable=False):
                print("\n✅ 静默时段已禁用")
                print("   请重启监控服务使配置生效")
        elif choice == "3":
            print("\n请输入新的时间（24小时制，格式: HH:MM）")
            start = input("开始时间: ").strip()
            end = input("结束时间: ").strip()

            try:
                sh, sm = map(int, start.split(":"))
                eh, em = map(int, end.split(":"))
                if not (
                    0 <= sh <= 23
                    and 0 <= sm <= 59
                    and 0 <= eh <= 23
                    and 0 <= em <= 59
                ):
                    raise ValueError()

                if update_env_config(start=start, end=end):
                    print(f"\n✅ 时间已更新为 {start} - {end}")
                    print("   请重启监控服务使配置生效")
            except ValueError:
                print("\n❌ 时间格式错误，请使用 HH:MM 格式（如 00:00）")
        elif choice == "4":
            show_current_status()
        elif choice == "5":
            if update_env_config(enable=True, start="00:00", end="07:00"):
                print("\n✅ 已配置夜间休息时段（00:00-07:00）")
                print("   请重启监控服务使配置生效")
        elif choice == "6":
            if update_env_config(enable=True, start="12:00", end="14:00"):
                print("\n✅ 已配置午休时段（12:00-14:00）")
                print("   请重启监控服务使配置生效")
        elif choice == "7":
            if update_env_config(enable=True, start="22:00", end="07:00"):
                print("\n✅ 已配置跨天时段（22:00-07:00）")
                print("   请重启监控服务使配置生效")
        elif choice == "0":
            print("\n再见！")
            break
        else:
            print("\n❌ 无效选项，请重新输入")

        input("\n按 Enter 键继续...")


if __name__ == "__main__":
    print("\n🛠️  推送静默时段配置工具\n")

    if not (project_root / ".env").exists():
        print("❌ 未找到 .env 文件")
        print("\n请先创建 .env 文件:")
        print("  cp env.example .env")
        sys.exit(1)

    try:
        main_menu()
    except KeyboardInterrupt:
        print("\n\n已取消操作")
    except Exception as e:
        print(f"\n❌ 发生错误: {e}")
        import traceback

        traceback.print_exc()
