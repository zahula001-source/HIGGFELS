import ipaddress
import re
from pydantic import BaseModel, Field, field_validator
from typing import Optional, Dict, Any, Literal
from datetime import datetime
import uuid

class ProxyConfig(BaseModel):
    type: str = "http"  # http, https, socks5, socks4
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None

class BrowserProxyConfig(ProxyConfig):
    type: Literal["http", "https", "socks4", "socks5"] = "http"
    port: int = Field(ge=1, le=65535)

    @field_validator("host")
    @classmethod
    def validate_host(cls, host: str) -> str:
        host = host.strip()
        if ":" in host:
            address = host[1:-1] if host.startswith("[") and host.endswith("]") else host
            return f"[{ipaddress.IPv6Address(address)}]"
        label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        if len(host) > 253 or not re.fullmatch(rf"{label}(?:\.{label})*\.?", host):
            raise ValueError("Địa chỉ proxy không hợp lệ")
        return host

class ProfileProxyUpdate(BaseModel):
    proxy: Optional[BrowserProxyConfig]

class ProfileCreate(BaseModel):
    name: str
    os: str = "windows"  # windows, macos, linux, random
    browser: str = "chromium"  # camoufox, chromium
    proxy: Optional[ProxyConfig] = None
    notes: Optional[str] = None
    fingerprint_preset: bool = True  # use real device presets
    ms_account: Optional[str] = None  # optional email|password|... for quick import

class Profile(BaseModel):
    id: str
    name: str
    os: str
    browser: str
    proxy: Optional[ProxyConfig] = None
    notes: Optional[str] = None
    fingerprint: Dict[str, Any] = {}
    user_data_dir: str
    created_at: str
    auto_random_fp: bool = False
    video_name_confirmed: bool = False
    last_used: Optional[str] = None
    status: str = "idle"  # idle, running
    extensions: str = ""

    @staticmethod
    def generate_id():
        return uuid.uuid4().hex[:12]

class LaunchRequest(BaseModel):
    headless: bool = False
    auto_random_fp: bool = False
    startup_urls: Optional[str] = None
    startup_mode: Optional[str] = None
    enable_ext_btn2: bool = False
    enable_ext: bool = False
    keep_open_after_check: bool = True
    check_free_gen_compact: bool = False
    check_free_gen_steps: Optional[list[str]] = None
    manual_open: bool = False
    auto_login: bool = True
    engine: str = "cloakbrowser"
    generate_ip: bool = False
    generate_hma: bool = False
    hma_region: str = "europe"
    j2_pool_key_id: Optional[str] = None


class CheckVideoReq(BaseModel):
    profile_id: str
    is_headless: bool = False
    cancel_first: bool = False
    engine: str = "chrome"
    generate_ip: bool = False
    generate_hma: bool = False
    hma_region: str = "europe"
    higgs_model: str = "vip"
    recheck_task_id: Optional[str] = None

class CancelGenReq(BaseModel):
    profile_id: str
    is_headless: bool = False
