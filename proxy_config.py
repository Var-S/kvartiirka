import ipaddress
import json
from pathlib import Path


LOCAL_PROXY_URL_FILE = Path(__file__).resolve().with_name(".kv-proxy-url")


def load_proxy_urls(path):
    records = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(records, list):
        raise ValueError("Ожидается массив прокси")
    urls = []
    for record in records:
        if not isinstance(record, dict) or "HTTP" not in (record.get("protos") or []):
            continue
        try:
            address = ipaddress.ip_address(record["ip"])
            port = record["port"]
        except (KeyError, ValueError, TypeError):
            continue
        if "%" in str(address) or type(port) is not int or not 1 <= port <= 65535:
            continue
        host = f"[{address}]" if address.version == 6 else str(address)
        urls.append(f"http://{host}:{port}")
    if not urls:
        raise ValueError("В файле нет подходящих HTTP-прокси")
    return list(dict.fromkeys(urls))
