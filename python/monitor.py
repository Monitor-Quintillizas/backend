# python/monitor.py
import ctypes
from ctypes import wintypes
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import psutil
    import requests
except ImportError as exc:
    print(f"Error: falta la dependencia '{exc.name}'. Instala con: pip install -r requirements.txt")
    sys.exit(1)


class _WindowsPerfInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", wintypes.DWORD),
        ("ProcessCount", wintypes.DWORD),
        ("ThreadCount", wintypes.DWORD),
    ]


class _PdhFmtCounterValue(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [
            ("longValue", ctypes.c_long),
            ("doubleValue", ctypes.c_double),
            ("largeValue", ctypes.c_longlong),
        ]

    _fields_ = [("CStatus", wintypes.DWORD), ("union", _U)]


class _PdhFmtCounterValueItemW(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", _PdhFmtCounterValue)]


class _WindowsGpuPdhSampler:
    """Muestreador ligero de contadores PDH de GPU en Windows (compatible con AMD, Intel y NVIDIA)."""

    PDH_FMT_DOUBLE = 0x00000200
    PDH_MORE_DATA = 0x800007D2

    def __init__(self) -> None:
        self._available = False
        self._pdh = None
        self._query = None
        self._mem_counter = None
        self._eng_counter = None
        self._primed = False
        self._init_query()

    def _init_query(self) -> None:
        if platform.system() != "Windows":
            return
        try:
            pdh = ctypes.windll.pdh
            query = ctypes.c_void_p()
            mem_counter = ctypes.c_void_p()
            eng_counter = ctypes.c_void_p()

            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                return

            rc_mem = pdh.PdhAddEnglishCounterW(
                query, r"\GPU Adapter Memory(*)\Dedicated Usage", 0, ctypes.byref(mem_counter)
            )
            rc_eng = pdh.PdhAddEnglishCounterW(
                query, r"\GPU Engine(*engtype_3D)\Utilization Percentage", 0, ctypes.byref(eng_counter)
            )
            if rc_mem != 0 and rc_eng != 0:
                pdh.PdhCloseQuery(query)
                return

            pdh.PdhCollectQueryData(query)
            self._pdh = pdh
            self._query = query
            self._mem_counter = mem_counter if rc_mem == 0 else None
            self._eng_counter = eng_counter if rc_eng == 0 else None
            self._available = True
        except Exception:
            self._available = False

    def _read_array(self, counter: ctypes.c_void_p) -> list[tuple[str, float]]:
        if not self._available or counter is None:
            return []
        buf_size = wintypes.DWORD(0)
        item_count = wintypes.DWORD(0)
        rc = self._pdh.PdhGetFormattedCounterArrayW(
            counter, self.PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), None
        )
        if (rc & 0xFFFFFFFF) != self.PDH_MORE_DATA or buf_size.value == 0:
            return []
        buf = ctypes.create_string_buffer(buf_size.value)
        rc = self._pdh.PdhGetFormattedCounterArrayW(
            counter, self.PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), buf
        )
        if rc != 0:
            return []
        arr = ctypes.cast(buf, ctypes.POINTER(_PdhFmtCounterValueItemW))
        return [(arr[i].szName or "", float(arr[i].FmtValue.union.doubleValue)) for i in range(item_count.value)]

    def sample(self) -> tuple[float | None, float | None]:
        if not self._available:
            return None, None
        try:
            if not self._primed:
                time.sleep(0.1)
                self._primed = True
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                return None, None

            vram_used_mb = None
            mem_items = self._read_array(self._mem_counter)
            if mem_items:
                max_bytes = max((val for _, val in mem_items if val >= 0), default=0.0)
                vram_used_mb = round(max_bytes / (1024 * 1024), 2)

            usage_pct = None
            eng_items = self._read_array(self._eng_counter)
            if eng_items:
                by_adapter: dict[str, float] = {}
                for name, val in eng_items:
                    if val < 0:
                        continue
                    adapter_key = name.split("_eng_", 1)[0] if "_eng_" in name else name
                    by_adapter[adapter_key] = by_adapter.get(adapter_key, 0.0) + val
                if by_adapter:
                    usage_pct = round(min(100.0, max(0.0, max(by_adapter.values()))), 2)

            return usage_pct, vram_used_mb
        except Exception:
            return None, None


_GPU_PDH_SAMPLER: _WindowsGpuPdhSampler | None = None
_PREV_IO_STATE: dict[str, object] = {"ts": None, "net": None, "disk": None}


def _parse_optional_float(raw: str) -> float | None:
    text = raw.strip()
    if not text or text.startswith("["):
        return None
    try:
        val = float(text)
        return val if val >= 0 else None
    except ValueError:
        return None


def _get_windows_perf_extras() -> dict:
    if platform.system() != "Windows":
        return {
            "process_count": len(psutil.pids()),
            "thread_count": None,
            "ram_committed_mb": None,
            "ram_commit_limit_mb": None,
            "ram_cached_mb": round(getattr(psutil.virtual_memory(), "cached", 0) / (1024 * 1024), 2)
            if hasattr(psutil.virtual_memory(), "cached")
            else None,
        }

    try:
        pi = _WindowsPerfInfo()
        pi.cb = ctypes.sizeof(pi)
        if ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb):
            page_mb = pi.PageSize / (1024 * 1024)
            return {
                "process_count": int(pi.ProcessCount),
                "thread_count": int(pi.ThreadCount),
                "ram_committed_mb": round(pi.CommitTotal * page_mb, 2),
                "ram_commit_limit_mb": round(pi.CommitLimit * page_mb, 2),
                "ram_cached_mb": round(pi.SystemCache * page_mb, 2),
            }
    except Exception:
        pass

    return {
        "process_count": len(psutil.pids()),
        "thread_count": None,
        "ram_committed_mb": None,
        "ram_commit_limit_mb": None,
        "ram_cached_mb": None,
    }


def _get_windows_registry_gpu() -> dict | None:
    if platform.system() != "Windows":
        return None
    try:
        import winreg

        base = r"SYSTEM\ControlSet001\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        best: dict | None = None
        best_score = -1.0

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as key:
            idx = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(key, idx)
                    idx += 1
                except OSError:
                    break
                if not subkey_name.isdigit():
                    continue
                try:
                    with winreg.OpenKey(key, subkey_name) as sk:
                        def read_reg(name: str):
                            try:
                                return winreg.QueryValueEx(sk, name)[0]
                            except OSError:
                                return None

                        desc = read_reg("DriverDesc")
                        if not isinstance(desc, str) or not desc.strip():
                            continue
                        desc = desc.strip()
                        qw_mem = read_reg("HardwareInformation.qwMemorySize")
                        mem_32 = read_reg("HardwareInformation.MemorySize")
                        drv = read_reg("DriverVersion")

                        vram_mb = None
                        if isinstance(qw_mem, int) and qw_mem > 0:
                            vram_mb = round(qw_mem / (1024 * 1024), 2)
                        elif isinstance(mem_32, (bytes, bytearray)) and len(mem_32) >= 4:
                            val = int.from_bytes(mem_32[:4], "little")
                            if val > 0:
                                vram_mb = round(val / (1024 * 1024), 2)
                        elif isinstance(mem_32, int) and mem_32 > 0:
                            vram_mb = round(mem_32 / (1024 * 1024), 2)

                        is_basic = "microsoft basic" in desc.lower()
                        score = (vram_mb or 0.0) + (0.0 if is_basic else 1.0)
                        if score > best_score:
                            best_score = score
                            best = {
                                "gpu_name": desc[:120],
                                "gpu_vram_total_mb": vram_mb,
                                "gpu_driver_version": str(drv).strip()[:60] if drv else None,
                            }
                except OSError:
                    continue
        return best
    except Exception:
        return None


def _get_nvidia_smi_gpu() -> dict | None:
    if not shutil.which("nvidia-smi"):
        return None
    try:
        kwargs = {
            "capture_output": True,
            "text": True,
            "timeout": 3,
        }
        if platform.system() == "Windows":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu,driver_version",
                "--format=csv,noheader,nounits",
            ],
            **kwargs,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None

        best: dict | None = None
        best_vram = -1.0
        for line in res.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 6:
                continue
            vram_total = _parse_optional_float(parts[1])
            vram_used = _parse_optional_float(parts[2])
            usage = _parse_optional_float(parts[3])
            temp = _parse_optional_float(parts[4])
            drv = parts[5] if parts[5] and not parts[5].startswith("[") else None

            if (vram_total or 0.0) >= best_vram:
                best_vram = vram_total or 0.0
                best = {
                    "gpu_name": parts[0][:120] if parts[0] else None,
                    "gpu_usage_pct": round(min(100.0, max(0.0, usage)), 2) if usage is not None else None,
                    "gpu_vram_total_mb": round(vram_total, 2) if vram_total is not None else None,
                    "gpu_vram_used_mb": round(vram_used, 2) if vram_used is not None else None,
                    "gpu_temp_c": round(temp, 2) if temp is not None else None,
                    "gpu_driver_version": drv[:60] if drv else None,
                }
        return best
    except Exception:
        return None


def _get_linux_drm_gpu() -> dict | None:
    if platform.system() != "Linux":
        return None
    try:
        best: dict | None = None
        best_vram = -1.0
        for card_dev in sorted(Path("/sys/class/drm").glob("card*/device")):
            vram_total_path = card_dev / "mem_info_vram_total"
            if not vram_total_path.is_file():
                continue
            total_bytes = int(vram_total_path.read_text(encoding="utf-8").strip())
            total_mb = round(total_bytes / (1024 * 1024), 2)
            used_path = card_dev / "mem_info_vram_used"
            busy_path = card_dev / "gpu_busy_percent"
            used_mb = (
                round(int(used_path.read_text(encoding="utf-8").strip()) / (1024 * 1024), 2)
                if used_path.is_file()
                else None
            )
            usage_pct = (
                round(float(busy_path.read_text(encoding="utf-8").strip()), 2)
                if busy_path.is_file()
                else None
            )
            temp_c = None
            for temp_file in card_dev.glob("hwmon/hwmon*/temp1_input"):
                try:
                    temp_c = round(int(temp_file.read_text(encoding="utf-8").strip()) / 1000.0, 2)
                    break
                except Exception:
                    pass
            if total_mb >= best_vram:
                best_vram = total_mb
                best = {
                    "gpu_name": f"GPU ({card_dev.parent.name})",
                    "gpu_usage_pct": usage_pct,
                    "gpu_vram_total_mb": total_mb,
                    "gpu_vram_used_mb": used_mb,
                    "gpu_temp_c": temp_c,
                    "gpu_driver_version": None,
                }
        return best
    except Exception:
        return None


def get_gpu_metrics() -> dict:
    global _GPU_PDH_SAMPLER

    nvidia_gpu = _get_nvidia_smi_gpu()
    if nvidia_gpu is not None:
        return nvidia_gpu

    if platform.system() == "Windows":
        if _GPU_PDH_SAMPLER is None:
            _GPU_PDH_SAMPLER = _WindowsGpuPdhSampler()
        reg_gpu = _get_windows_registry_gpu() or {}
        usage_pct, vram_used_mb = _GPU_PDH_SAMPLER.sample()
        vram_total_mb = reg_gpu.get("gpu_vram_total_mb")
        if vram_used_mb is not None and vram_total_mb is not None:
            vram_used_mb = min(vram_used_mb, vram_total_mb)
        return {
            "gpu_name": reg_gpu.get("gpu_name"),
            "gpu_usage_pct": usage_pct,
            "gpu_vram_total_mb": vram_total_mb,
            "gpu_vram_used_mb": vram_used_mb,
            "gpu_temp_c": None,
            "gpu_driver_version": reg_gpu.get("gpu_driver_version"),
        }

    linux_gpu = _get_linux_drm_gpu()
    if linux_gpu is not None:
        return linux_gpu

    return {
        "gpu_name": None,
        "gpu_usage_pct": None,
        "gpu_vram_total_mb": None,
        "gpu_vram_used_mb": None,
        "gpu_temp_c": None,
        "gpu_driver_version": None,
    }


def get_active_network_info() -> tuple[str | None, int | None]:
    try:
        stats = psutil.net_if_stats()
        per_nic = psutil.net_io_counters(pernic=True)
        best_name = None
        best_speed = None
        best_traffic = -1

        for iface, st in stats.items():
            if not st.isup:
                continue
            low = iface.lower()
            if "loopback" in low or low == "lo":
                continue
            nic_io = per_nic.get(iface)
            traffic = (nic_io.bytes_sent + nic_io.bytes_recv) if nic_io else 0
            if traffic > best_traffic:
                best_traffic = traffic
                best_name = iface[:100]
                best_speed = int(st.speed) if st.speed and st.speed > 0 else None

        return best_name, best_speed
    except Exception:
        return None, None


def load_env_file(env_path: Path) -> None:
    if not env_path.is_file():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if not key:
            continue

        if (value.startswith('"') and value.endswith('"')) or (
            value.startswith("'") and value.endswith("'")
        ):
            value = value[1:-1]

        os.environ.setdefault(key, value)


def load_config() -> tuple[str, str, float]:
    script_dir = Path(__file__).resolve().parent
    load_env_file(script_dir / ".env")
    if Path.cwd() != script_dir:
        load_env_file(Path.cwd() / ".env")

    api_url = os.getenv("API_URL", "").strip()
    agent_key = os.getenv("AGENT_KEY", "").strip()
    interval_raw = os.getenv("INTERVAL", "").strip()

    missing = []
    if not api_url:
        missing.append("API_URL")
    if not agent_key:
        missing.append("AGENT_KEY")
    if not interval_raw:
        missing.append("INTERVAL")

    if missing:
        print(
            f"Error de configuración: faltan las variables {', '.join(missing)}. "
            "Defínelas en el entorno o en un archivo .env (consulta .env.example)."
        )
        sys.exit(1)

    try:
        interval = float(interval_raw)
        if interval <= 0:
            raise ValueError
    except ValueError:
        print("Error de configuración: INTERVAL debe ser un número mayor a 0.")
        sys.exit(1)

    if "action=" not in api_url:
        separator = "&" if "?" in api_url else "?"
        api_url = f"{api_url}{separator}action=report_metrics"

    return api_url, agent_key, interval


def get_system_metrics() -> dict:
    global _PREV_IO_STATE

    if _PREV_IO_STATE["ts"] is None:
        _PREV_IO_STATE["ts"] = time.monotonic()
        _PREV_IO_STATE["net"] = psutil.net_io_counters()
        _PREV_IO_STATE["disk"] = psutil.disk_io_counters()

    cpu = psutil.cpu_percent(interval=0.2)
    now_mono = time.monotonic()
    cur_net = psutil.net_io_counters()
    cur_disk = psutil.disk_io_counters()

    dt = max(0.05, now_mono - float(_PREV_IO_STATE["ts"]))
    prev_net = _PREV_IO_STATE["net"]
    prev_disk = _PREV_IO_STATE["disk"]

    net_sent_kbps = (
        round(max(0.0, (cur_net.bytes_sent - prev_net.bytes_sent) * 8 / dt / 1000.0), 2)
        if cur_net and prev_net
        else None
    )
    net_recv_kbps = (
        round(max(0.0, (cur_net.bytes_recv - prev_net.bytes_recv) * 8 / dt / 1000.0), 2)
        if cur_net and prev_net
        else None
    )
    disk_read_kbps = (
        round(max(0.0, (cur_disk.read_bytes - prev_disk.read_bytes) / dt / 1024.0), 2)
        if cur_disk and prev_disk
        else None
    )
    disk_write_kbps = (
        round(max(0.0, (cur_disk.write_bytes - prev_disk.write_bytes) / dt / 1024.0), 2)
        if cur_disk and prev_disk
        else None
    )

    _PREV_IO_STATE["ts"] = now_mono
    _PREV_IO_STATE["net"] = cur_net
    _PREV_IO_STATE["disk"] = cur_disk

    ram = psutil.virtual_memory()
    root_path = os.getenv("SystemDrive", "C:") + "\\" if platform.system() == "Windows" else "/"
    disk = psutil.disk_usage(root_path)
    uptime_seconds = max(0, int(time.time() - psutil.boot_time()))

    freq = psutil.cpu_freq()
    cpu_freq_ghz = None
    if freq:
        mhz = freq.current if freq.current and freq.current > 0 else freq.max
        if mhz and mhz > 0:
            cpu_freq_ghz = round(mhz / 1000.0, 2)

    perf_extras = _get_windows_perf_extras()
    net_iface, net_link_mbps = get_active_network_info()
    gpu_metrics = get_gpu_metrics()

    return {
        "cpu_usage_pct": float(cpu),
        "cpu_cores_logical": psutil.cpu_count(logical=True),
        "cpu_cores_physical": psutil.cpu_count(logical=False) or psutil.cpu_count(logical=True),
        "cpu_freq_ghz": cpu_freq_ghz,
        "process_count": perf_extras["process_count"],
        "thread_count": perf_extras["thread_count"],
        "ram_total_mb": round(ram.total / (1024 * 1024), 2),
        "ram_used_mb": round(ram.used / (1024 * 1024), 2),
        "ram_free_mb": round(ram.available / (1024 * 1024), 2),
        "ram_usage_pct": float(ram.percent),
        "ram_committed_mb": perf_extras["ram_committed_mb"],
        "ram_commit_limit_mb": perf_extras["ram_commit_limit_mb"],
        "ram_cached_mb": perf_extras["ram_cached_mb"],
        "disk_total_gb": round(disk.total / (1024 ** 3), 2),
        "disk_used_gb": round(disk.used / (1024 ** 3), 2),
        "disk_free_gb": round(disk.free / (1024 ** 3), 2),
        "disk_usage_pct": float(disk.percent),
        "disk_read_kbps": disk_read_kbps,
        "disk_write_kbps": disk_write_kbps,
        "net_interface_name": net_iface,
        "net_sent_kbps": net_sent_kbps,
        "net_recv_kbps": net_recv_kbps,
        "net_link_speed_mbps": net_link_mbps,
        "gpu_name": gpu_metrics["gpu_name"],
        "gpu_usage_pct": gpu_metrics["gpu_usage_pct"],
        "gpu_vram_total_mb": gpu_metrics["gpu_vram_total_mb"],
        "gpu_vram_used_mb": gpu_metrics["gpu_vram_used_mb"],
        "gpu_temp_c": gpu_metrics["gpu_temp_c"],
        "gpu_driver_version": gpu_metrics["gpu_driver_version"],
        "hostname": platform.node(),
        "os_name": f"{platform.system()} {platform.release()}",
        "os_machine": platform.machine(),
        "uptime_seconds": uptime_seconds,
    }


def extract_error_detail(response: requests.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("Error")
            if isinstance(err, dict) and err.get("Description"):
                return str(err["Description"])
            if payload.get("mensaje"):
                return str(payload["mensaje"])
    except ValueError:
        pass
    return response.reason or "Error desconocido"


def run_agent() -> None:
    endpoint_url, agent_key, interval = load_config()
    headers = {
        "X-Agent-Key": agent_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    print(f"Agente iniciado. Enviando métricas a {endpoint_url} cada {interval:g}s (Ctrl + C para salir).")

    while True:
        timestamp = datetime.now().strftime("%H:%M:%S")
        try:
            metrics = get_system_metrics()
            response = requests.post(endpoint_url, json=metrics, headers=headers, timeout=15)

            if response.ok:
                gpu_summary = (
                    f"GPU {metrics['gpu_usage_pct']}%"
                    if metrics.get("gpu_usage_pct") is not None
                    else "GPU N/D"
                )
                print(
                    f"[{timestamp}] Enviado ({metrics['hostname']}): "
                    f"CPU {metrics['cpu_usage_pct']}% | "
                    f"RAM {metrics['ram_usage_pct']}% | "
                    f"Disco {metrics['disk_usage_pct']}% | "
                    f"{gpu_summary}"
                )
                try:
                    data = response.json()
                    if isinstance(data, dict) and data.get("alert_triggered"):
                        print(f"[{timestamp}] Alerta disparada en el servidor ({len(data.get('active_alerts', []))}).")
                except ValueError:
                    pass
            else:
                detail = extract_error_detail(response)
                print(
                    f"[{timestamp}] Aviso: el backend respondió HTTP {response.status_code} ({detail}). "
                    f"Reintentando en {interval:g}s..."
                )
        except requests.exceptions.RequestException as exc:
            print(
                f"[{timestamp}] Aviso: no se pudo conectar con el backend ({exc.__class__.__name__}). "
                f"Reintentando en {interval:g}s..."
            )
        except Exception as exc:
            print(f"[{timestamp}] Aviso al recolectar/enviar métricas: {exc}. Reintentando en {interval:g}s...")

        time.sleep(interval)


if __name__ == "__main__":
    try:
        run_agent()
    except KeyboardInterrupt:
        print("\nAgente detenido correctamente.")
        sys.exit(0)