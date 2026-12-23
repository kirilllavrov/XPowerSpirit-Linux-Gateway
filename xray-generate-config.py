#!/usr/bin/env python3
"""
Xray Config Generator for DietPi (Debian ARM) TProxy

Вход — унифицированный JSON от xray-sub-parser.py:
  {"hole": bool, "remarks": str, "reason": str, "outbounds": [...]}

DIRECT-режим:
  Если подписка истекла ("hole") или в профиле не осталось рабочих серверов
  (пустой outbounds — например, исчерпан лимит устройств), генерируется
  DIRECT-конфиг: весь трафик идёт напрямую, прокси отключены.

Балансировка:
  Используется стратегия leastLoad с burstObservatory для выбора наиболее стабильного прокси.
"""

import json
import os
import sys
import time
import argparse

# ============================================
#   КОНФИГУРАЦИЯ
# ============================================

# Переопределяется переменной окружения XRAY_SETTINGS_PATH (используется в тестах)
SETTINGS_PATH = os.environ.get("XRAY_SETTINGS_PATH", "/etc/xray/settings.json")
CONFIG_DIR = os.path.dirname(SETTINGS_PATH) or "/etc/xray"
STATE_DIR = os.path.join(CONFIG_DIR, "state")

# settings.json — единственный источник настроек.
# Значения по умолчанию ниже нужны только для settings.json от старых версий,
# где соответствующих ключей ещё нет.
DEFAULT_TCP_KEEPALIVE_INTERVAL = 30

# Теги балансировщиков. Основной пул — leastLoad (по нагрузке), отдельный для
# игр и стриминга — leastPing (по задержке): в играх важна именно она.
BALANCER_TAG = "balancer"
STREAMING_TAG = "balancer-stream"

# Теги прокси второго профиля (пул игр и стриминга) получают префикс: в подписке
# обе группы называют серверы одинаково (proxy, proxy-2, …), а в одном конфиге
# теги обязаны быть уникальными
STREAM_PREFIX = "stream-"
DEFAULT_DNS_SERVERS = [
    {
        "address": "https+local://common.dot.dns.yandex.net/dns-query",
        "domains": ["geosite:category-ru"],
        "expectedIPs": ["geoip:ru"],
        "skipFallback": True
    },
    {
        "address": "https+local://cloudflare-dns.com/dns-query",
        "skipFallback": False
    },
    {
        "address": "https+local://dns.comss.one/dns-query",
        "skipFallback": False
    },
    {
        "address": "https+local://doh.ffmuc.net/dns-query",
        "skipFallback": False
    }
]
DEFAULT_DNS_HOSTS = {
    "common.dot.dns.yandex.net": ["77.88.8.1", "77.88.8.8"],
    "cloudflare-dns.com": ["1.0.0.1", "1.1.1.1"],
    "dns.comss.one": ["185.146.157.78", "195.133.25.16", "212.109.195.93", "212.109.221.20"],
    "doh.ffmuc.net": ["5.1.66.255"]
}

_settings_cache = None


def load_settings() -> dict:
    """Загружает settings.json (единственный источник настроек)"""
    global _settings_cache
    if _settings_cache is None:
        try:
            with open(SETTINGS_PATH, encoding="utf-8") as f:
                _settings_cache = json.load(f)
        except FileNotFoundError:
            print(f"  [!] {SETTINGS_PATH} не найден — используются значения по умолчанию",
                  file=sys.stderr)
            _settings_cache = {}
        except Exception as e:
            # Настройки — источник истины: битый файл нельзя молча игнорировать
            print(f"  [X] Не удалось прочитать {SETTINGS_PATH}: {e}", file=sys.stderr)
            sys.exit(1)

        if not isinstance(_settings_cache, dict):
            print(f"  [X] {SETTINGS_PATH}: ожидался JSON-объект", file=sys.stderr)
            sys.exit(1)
    return _settings_cache


def setting(path: str, default=None):
    """Читает значение по пути вида "xray.bypass_mark"; default — если ключа нет"""
    node = load_settings()
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return default if node is None else node


def load_routing() -> dict:
    """Загружает routing-категории из settings.json"""
    return setting("routing", {})

def log_error(msg: str) -> None:
    """Выводит сообщение об ошибке в stderr"""
    print(msg, file=sys.stderr)


def migrate_stream_settings(ob: dict) -> None:
    """
    Приводит streamSettings подписки к актуальному Xray 26.12.22+:
      - удаляет tlsSettings.allowInsecure (поле удалено);
      - wsSettings/httpupgradeSettings.headers.Host -> independent host;
      - xhttpSettings.host массив -> строка;
      - старый транспорт http/h2 -> xhttp stream-one.
    """
    stream = ob.get("streamSettings")
    if not isinstance(stream, dict):
        return

    tls = stream.get("tlsSettings")
    if isinstance(tls, dict):
        tls.pop("allowInsecure", None)

    for key in ("wsSettings", "httpupgradeSettings"):
        ws = stream.get(key)
        if not isinstance(ws, dict):
            continue
        headers = ws.get("headers")
        if not isinstance(headers, dict):
            continue
        for hkey in list(headers):
            if hkey.lower() == "host":
                host = headers.pop(hkey)
                if host and not ws.get("host"):
                    ws["host"] = str(host)
        if not headers:
            ws.pop("headers", None)

    xhttp = stream.get("xhttpSettings")
    if isinstance(xhttp, dict) and isinstance(xhttp.get("host"), list):
        hosts = xhttp["host"]
        xhttp["host"] = str(hosts[0]) if hosts else ""

    net_key = "method" if "method" in stream else "network"
    net = stream.get(net_key)
    if isinstance(net, str) and net.lower() in ("http", "h2", "http2"):
        stream[net_key] = "xhttp"
        old_http = stream.pop("httpSettings", None)
        xhttp = stream.get("xhttpSettings")
        if not isinstance(xhttp, dict):
            xhttp = {}
            stream["xhttpSettings"] = xhttp
        if isinstance(old_http, dict):
            if old_http.get("path") and not xhttp.get("path"):
                xhttp["path"] = old_http["path"]
            old_host = old_http.get("host")
            if isinstance(old_host, list):
                old_host = old_host[0] if old_host else None
            if old_host and not xhttp.get("host"):
                xhttp["host"] = str(old_host)
        xhttp.setdefault("mode", "stream-one")


def flatten_outbound_settings(settings) -> dict:
    """
    Xray 26.12.22+ удалил вложенные settings outbound'ов:
      VLESS/VMess: settings.vnext -> address/port/id/... в settings
      Trojan/Shadowsocks: settings.servers -> address/port/... в settings
    """
    if not isinstance(settings, dict):
        return settings

    if isinstance(settings.get("vnext"), list) and settings["vnext"]:
        first = settings["vnext"][0] or {}
        users = first.get("users") or [{}]
        user = users[0] if isinstance(users[0], dict) else {}
        flat = {"address": first.get("address", ""), "port": first.get("port", 443)}
        for key, value in user.items():
            if value not in (None, ""):
                flat[key] = value
        for key, value in settings.items():
            if key not in ("vnext", "servers"):
                flat.setdefault(key, value)
        return flat

    if isinstance(settings.get("servers"), list) and settings["servers"]:
        first = settings["servers"][0] or {}
        flat = dict(first)
        for key, value in settings.items():
            if key not in ("vnext", "servers"):
                flat.setdefault(key, value)
        return flat

    return settings


def normalize_outbound(ob: dict) -> dict:
    """
    Дополняет outbound из подписки недостающими полями.
    Добавляет sockopt (mark, tcpKeepAliveInterval) и отключает mux.
    """
    # Убеждаемся, что streamSettings существует
    if "streamSettings" not in ob:
        ob["streamSettings"] = {}

    # Добавляем sockopt с правильными параметрами
    if "sockopt" not in ob["streamSettings"]:
        ob["streamSettings"]["sockopt"] = {}

    ob["streamSettings"]["sockopt"]["mark"] = setting("xray.bypass_mark", 2)
    ob["streamSettings"]["sockopt"]["tcpKeepAliveInterval"] = setting(
        "xray.tcp_keepalive_interval", DEFAULT_TCP_KEEPALIVE_INTERVAL)

    migrate_stream_settings(ob)

    # Плоский формат settings (Xray 26.12.22+)
    ob["settings"] = flatten_outbound_settings(ob.get("settings", {}))

    # Отключаем mux (не нужен для TProxy). Легаси-поле верхнего уровня
    # больше не поддерживается: настройка живёт в settings.multiplex.
    ob.pop("mux", None)
    if isinstance(ob.get("settings"), dict):
        multiplex = ob["settings"].get("multiplex")
        if isinstance(multiplex, dict):
            multiplex["enabled"] = False
        else:
            ob["settings"]["multiplex"] = {"enabled": False}

    return ob


# Схемы DNS-сервера, которые резолвят свой домен сами (local-режимы) —
# по документации они не проходят через routing, а разрешаются системой.
LOCAL_DNS_SCHEMES = ("https+local://", "tcp+local://", "quic+local://")


def check_doh_pinned(servers: list, hosts: dict) -> None:
    """
    DoH/DoT-сервер, заданный доменом без IP в dns.hosts, даёт петлю резолвинга:
    local-режим разрешает домен через систему (dnsmasq → Xray :53 → тот же DoH).
    Документация прямо советует держать IP таких серверов в hosts
    («注意可能的回环问题, hosts 可能有帮助»).
    """
    unpinned = []
    for server in servers:
        address = server.get("address") if isinstance(server, dict) else server
        if not isinstance(address, str):
            continue
        scheme = next((s for s in LOCAL_DNS_SCHEMES if address.startswith(s)), None)
        if not scheme:
            continue
        host = address[len(scheme):].split("/")[0].split(":")[0]
        if "." not in host:          # IP-литерал — резолвить нечего
            continue
        if host not in hosts:
            unpinned.append(host)

    if unpinned:
        for host in unpinned:
            print(f"  [X] {SETTINGS_PATH} → dns.servers: {host} не закреплён в dns.hosts",
                  file=sys.stderr)
        print("  [X] local-режим (https+local://) резолвит домен через систему:",
              file=sys.stderr)
        print("      dnsmasq → Xray :53 → тот же DoH = петля резолвинга.", file=sys.stderr)
        print("      Добавьте IP сервера в dns.hosts (ключ = домен, значение = массив IP).",
              file=sys.stderr)
        sys.exit(1)


# ============================================
#   БАЗОВАЯ КОНФИГУРАЦИЯ
# ============================================

def base_config() -> dict:
    """Возвращает базовую конфигурацию Xray с TProxy и DNS (параметры — из settings.json)"""
    tproxy_port = setting("xray.tproxy_port", 12345)
    dns_in_port = setting("xray.dns_in_port", 15353)

    # settings.json от старых версий: dns.servers был строкой "1.1.1.1 8.8.8.8",
    # а dns.hosts отсутствовал. Подставляем значения по умолчанию, иначе Xray
    # откажется грузить конфиг (servers должен быть массивом).
    dns_servers = setting("dns.servers", DEFAULT_DNS_SERVERS)
    if not isinstance(dns_servers, list) or not dns_servers:
        log_error("  [!] settings.json: dns.servers должен быть массивом — "
                  "использую значения по умолчанию")
        dns_servers = DEFAULT_DNS_SERVERS

    dns_hosts = setting("dns.hosts", DEFAULT_DNS_HOSTS)
    if not isinstance(dns_hosts, dict) or not dns_hosts:
        log_error("  [!] settings.json: dns.hosts должен быть объектом — "
                  "использую значения по умолчанию")
        dns_hosts = DEFAULT_DNS_HOSTS

    check_doh_pinned(dns_servers, dns_hosts)

    # Блокировка на уровне DNS: в hosts пишется "#N" — по документации такой
    # ответ отвергает запрос с rcode N («如果「域名」是井号后加数字的形式…»).
    # hosts проверяется ДО серверов, поэтому заблокированный домен не тратит
    # запрос к резолверу и не получает адрес — соединение не начинается.
    #
    # Источник — dns.block_domains. У settings.json прошлых версий такого ключа
    # нет, там блокировка бралась из routing.block.domains: читаем его как запасной.
    if setting("dns.block_via_dns", True):
        rcode = setting("dns.block_rcode", 3)
        block_list = setting("dns.block_domains", None)
        if block_list is None:
            block_list = load_routing().get("block", {}).get("domains", [])
        for pattern in block_list:
            if pattern in dns_hosts:
                print(f"  [X] {pattern} есть и в dns.hosts, и в dns.block_domains:",
                      file=sys.stderr)
                print("      одно значение не может быть и адресом, и отказом",
                      file=sys.stderr)
                sys.exit(1)
            dns_hosts[pattern] = f"#{rcode}"

    base = {
        "log": {
            "loglevel": setting("log.loglevel", "none"),
            "access": setting("log.access", "/var/log/xray-access.log"),
            "error": setting("log.error", "/var/log/xray-error.log")
        },
        "dns": {
            "tag": "dns-inbuilt",
            "queryStrategy": setting("dns.query_strategy", "UseIPv4"),
            "disableCache": setting("dns.disable_cache", False),
            "serveStale": setting("dns.serve_stale", True),
            "serveExpiredTTL": setting("dns.serve_expired_ttl", 1800),
            "disableFallback": setting("dns.disable_fallback", False),
            "disableFallbackIfMatch": setting("dns.disable_fallback_if_match", True),
            "enableParallelQuery": setting("dns.enable_parallel_query", True),
            "hosts": dns_hosts,
            "servers": dns_servers
        },
        "inbounds": [
            {
                "tag": "tproxy-in",
                "listen": "0.0.0.0",
                "port": tproxy_port,
                "protocol": "tunnel",
                "settings": {
                    "allowedNetwork": "tcp,udp",
                    "followRedirect": True
                },
                "streamSettings": {
                    "sockopt": {
                        "tproxy": "tproxy"
                    }
                },
                "sniffing": {
                    "enabled": True,
                    "destOverride": ["http", "tls"],
                    "routeOnly": True
                }
            },
            {
                "tag": "dns-in",
                "listen": "127.0.0.1",
                "port": dns_in_port,
                "protocol": "tunnel",
                "settings": {
                    "allowedNetwork": "tcp,udp"
                }
            }
        ]
    }

    # Статистика и API: нужны `xpower status` / `xpower traffic`.
    # Упрощённый режим (api.listen) не требует отдельного inbound и правила
    # роутинга; ключи статистики — outbound>>>tag>>>traffic>>>uplink|downlink.
    if setting("api.enabled", True):
        base["stats"] = {}
        base["api"] = {
            "tag": "api",
            "listen": f"127.0.0.1:{setting('api.listen_port', 10085)}",
            "services": ["StatsService"],
        }
        base["policy"] = {
            "system": {
                "statsInboundUplink": True,
                "statsInboundDownlink": True,
                "statsOutboundUplink": True,
                "statsOutboundDownlink": True,
            }
        }

    return base


def write_status(mode: str, servers: int, reason: str, profile: str) -> None:
    """
    Пишет состояние подписки в <CONFIG_DIR>/state/status.json — его читает
    `xpower status`, чтобы показать режим, причину DIRECT-режима и профиль.
    """
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        payload = {
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "mode": mode,
            "servers": servers,
            "reason": reason,
            "profile": profile,
        }
        with open(os.path.join(STATE_DIR, "status.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log_error(f"  [!] Не удалось записать status.json: {e}")


def build_direct_config() -> dict:
    """Создаёт DIRECT-конфиг (без прокси) для режима 'hole'"""
    cfg = base_config()
    cfg["outbounds"] = [
        _default_direct_outbound(),
        _default_block_outbound(),
        build_dns_outbound()
    ]
    rt = load_routing()
    doh = rt.get("doh_bypass", [])
    block_domains = rt.get("block", {}).get("domains", [])
    direct_ips = rt.get("direct", {}).get("ips", [])
    direct_domains = rt.get("direct", {}).get("domains", [])

    # Пустой block.domains — норма: блокировка целиком лежит на DNS
    # (dns.block_domains). Правило без единого условия не создаём.
    rules = [
        {
            "type": "field",
            "inboundTag": ["dns-in"],
            "outboundTag": "dns-out"
        },
        {
            "type": "field",
            "inboundTag": ["tproxy-in"],
            "port": "53",
            "outboundTag": "dns-out"
        },
        {
            "type": "field",
            "domain": doh,
            "outboundTag": "direct"
        },
    ]
    if block_domains:
        rules.append({
            "type": "field",
            "domain": block_domains,
            "outboundTag": "block"
        })
    # QUIC блокируется и в DIRECT-режиме: ключ один на все режимы
    if rt.get("block_quic", False):
        rules.append({
            "type": "field",
            "port": "443",
            "network": "udp",
            "outboundTag": "block"
        })
    rules.extend([
        {
            "type": "field",
            "ip": direct_ips,
            "outboundTag": "direct"
        },
        {
            "type": "field",
            "domain": direct_domains,
            "outboundTag": "direct"
        },
        {
            "type": "field",
            "network": "tcp,udp",
            "outboundTag": "direct"
        }
    ])

    cfg["routing"] = {
        "domainStrategy": setting("routing.domain_strategy", "IPOnDemand"),
        "rules": rules
    }
    return cfg


def build_dns_outbound() -> dict:
    """Создаёт outbound 'dns-out' с hijack во встроенный DNS"""
    return {
        "protocol": "dns",
        "tag": "dns-out",
        "settings": {
            "rules": [
                {
                    "action": "hijack",
                    "qType": "1,28"
                }
            ]
        }
    }


def build_rules(proxy_outbounds: list, stream_enabled: bool = None) -> list:
    """
    Строит правила маршрутизации.
    Если proxy_outbounds пуст — все правила ведут на direct.
    Если несколько прокси — использует балансировщик.
    """
    rt = load_routing()
    doh = rt.get("doh_bypass", [])
    block_domains = rt.get("block", {}).get("domains", [])
    direct_ips = rt.get("direct", {}).get("ips", [])
    direct_domains = rt.get("direct", {}).get("domains", [])
    direct_bittorrent = rt.get("direct", {}).get("bittorrent", True)
    block_quic = rt.get("block_quic", False)
    proxy_domains = rt.get("proxy", {}).get("domains", [])

    rules = [
        # DNS inbound (принимает на IP шлюза:53) → dns-out (hijack → dns-inbuilt)
        {
            "type": "field",
            "inboundTag": ["dns-in"],
            "outboundTag": "dns-out"
        },
        # Клиентский DNS (порт 53 через TProxy) → dns-out (hijack → dns-inbuilt)
        {
            "type": "field",
            "inboundTag": ["tproxy-in"],
            "port": "53",
            "outboundTag": "dns-out"
        },
        # Ловим прямой DoH от браузеров — отправляем напрямую (уже зашифрован)
        {
            "type": "field",
            "domain": doh,
            "outboundTag": "direct"
        },
    ]

    # Блокировка рекламы. Пустой block.domains — норма: блокировка целиком
    # лежит на DNS (dns.block_domains), а правило без единого условия
    # не создаётся — иначе оно перехватило бы весь трафик.
    if block_domains:
        rules.append({
            "type": "field",
            "domain": block_domains,
            "outboundTag": "block"
        })

    rules += [
        # NTP (порт 123) — напрямую
        {
            "type": "field",
            "port": "123",
            "network": "udp",
            "outboundTag": "direct"
        },
    ]

    # QUIC (UDP/443). По умолчанию не блокируется: HTTP/3 проходит через прокси.
    # Тот же ключ routing.block_quic управляет drop-правилом в nftables
    if block_quic:
        rules.append({
            "type": "field",
            "port": "443",
            "network": "udp",
            "outboundTag": "block"
        })

    rules += [
        # Локальные и российские IP — напрямую
        {
            "type": "field",
            "ip": direct_ips,
            "outboundTag": "direct"
        },
        # Локальные и российские домены — напрямую
        {
            "type": "field",
            "domain": direct_domains,
            "outboundTag": "direct"
        },
    ]

    # Незашифрованный BitTorrent — напрямую.
    # Требует sniffing.enabled на inbound'е (см. base_config), иначе правило
    # не сработает. Правило стоит до прокси-правил, чтобы BT к зарубежным
    # пирам не уходил в прокси.
    if direct_bittorrent:
        rules.append({
            "type": "field",
            "protocol": ["bittorrent"],
            "outboundTag": "direct"
        })

    if proxy_outbounds:
        use_balancer = len(proxy_outbounds) > 1
        target = BALANCER_TAG if use_balancer else proxy_outbounds[0]["tag"]
        route_key = "balancerTag" if use_balancer else "outboundTag"

        # Игры и стриминг — в отдельный пул с leastPing: там решает задержка,
        # а не загрузка узла. Если пул не создаётся — туда же, куда всё остальное.
        if stream_enabled is None:
            stream_enabled = streaming_enabled(proxy_outbounds)
        # Пул стриминга — всегда балансировщик, поэтому ключ правила свой.
        # Он не зависит от числа серверов в основном профиле: при одном прокси
        # route_key был бы outboundTag, и тег балансировщика попал бы не туда.
        if stream_enabled:
            rules.append({
                "type": "field",
                "domain": proxy_domains,
                "balancerTag": STREAMING_TAG
            })
        else:
            rules.append({
                "type": "field",
                "domain": proxy_domains,
                route_key: target
            })

        # Весь остальной трафик
        rules.append({
            "type": "field",
            "network": "tcp,udp",
            route_key: target
        })
    else:
        rules.append({
            "type": "field",
            "network": "tcp,udp",
            "outboundTag": "direct"
        })

    return rules


def build_balancer(proxy_outbounds: list, tag: str = BALANCER_TAG,
                   strategy: str = None) -> dict:
    """
    Создаёт конфигурацию балансировщика по параметрам из settings.json:
      balancer.expected      — сколько лучших серверов использовать
      balancer.max_rtt       — отсечка по максимальному RTT
      balancer.baselines     — допустимое стандартное отклонение RTT (джиттер)
      balancer.fallback_tag  — outbound, если недоступны все
      balancer.streaming     — отдельный пул для игр/стриминга (enabled, strategy)

    strategy без settings — для leastPing: параметры стратегии (maxRTT/baselines)
    относятся только к leastLoad, документированы они именно для него.
    """
    selector = [ob["tag"] for ob in proxy_outbounds]
    strategy_type = strategy or "leastLoad"
    strategy_block = {"type": strategy_type}

    if strategy_type == "leastLoad":
        # expected не может превышать число серверов
        expected = setting("balancer.expected", 2)
        strategy_block["settings"] = {
            "expected": min(int(expected), len(proxy_outbounds)),
            "maxRTT": setting("balancer.max_rtt", "800ms"),
            "baselines": setting("balancer.baselines", ["200ms"]),
        }

    return {
        "tag": tag,
        "selector": selector,
        "strategy": strategy_block,
        "fallbackTag": setting("balancer.fallback_tag", "direct"),
    }


def streaming_pool(proxy_outbounds: list, streaming_outbounds: list = None) -> list:
    """
    Прокси для пула игр и стриминга.
    Если в подписке нашёлся отдельный профиль (balancer.streaming.profile) —
    берём его серверы, иначе пул собирается из основного профиля.
    Пустой список — пул не нужен.
    """
    if not setting("balancer.streaming.enabled", True):
        return []
    if streaming_outbounds:
        return streaming_outbounds
    return proxy_outbounds if len(proxy_outbounds) > 1 else []


def streaming_enabled(proxy_outbounds: list, streaming_outbounds: list = None) -> bool:
    return bool(streaming_pool(proxy_outbounds, streaming_outbounds))


def streaming_strategy() -> str:
    return setting("balancer.streaming.strategy", "leastPing")


def build_burst_observatory(proxy_outbounds: list) -> dict:
    """
    Создаёт burstObservatory по параметрам из settings.json (секция observatory).
    Используется со стратегией leastLoad.
    """
    subject_selector = [ob["tag"] for ob in proxy_outbounds]
    return {
        "burstObservatory": {
            "subjectSelector": subject_selector,
            "pingConfig": {
                "destination": setting("observatory.destination",
                                       "https://connectivitycheck.gstatic.com/generate_204"),
                "interval": setting("observatory.interval", "1m"),
                "sampling": setting("observatory.sampling", 10),
                "timeout": setting("observatory.timeout", "15s"),
                "httpMethod": setting("observatory.http_method", "GET"),
            }
        }
    }


# ============================================
#   СБОРКА КОНФИГА
# ============================================

def _default_direct_outbound() -> dict:
    return {
        "protocol": "freedom",
        "tag": "direct",
        "streamSettings": {
            "sockopt": {
                "mark": setting("xray.bypass_mark", 2),
                "tcpKeepAliveInterval": setting(
                    "xray.tcp_keepalive_interval", DEFAULT_TCP_KEEPALIVE_INTERVAL),
                "domainStrategy": setting("xray.direct_domain_strategy", "UseIPv4"),
            }
        }
    }

def _default_block_outbound() -> dict:
    return {
        "protocol": "freedom",
        "tag": "block",
        "settings": {
            "firewall": [
                {
                    "action": "block",
                    "reply": {"type": "http"}
                }
            ]
        }
    }

def write_config(cfg: dict, output_path: str) -> None:
    """Записывает config.json на диск"""
    with open(output_path, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def assemble_config(proxy_outbounds: list, output_path: str,
                    streaming_outbounds: list = None):
    """Собирает полный конфиг Xray из списка прокси-серверов и сохраняет."""
    if not proxy_outbounds:
        print("  [!] Нет прокси-серверов — DIRECT-режим", file=sys.stderr)

    streaming_outbounds = streaming_outbounds or []
    stream_pool = streaming_pool(proxy_outbounds, streaming_outbounds)

    cfg = base_config()
    cfg["outbounds"] = proxy_outbounds + streaming_outbounds + [
        _default_direct_outbound(),
        _default_block_outbound(),
        build_dns_outbound()
    ]

    # Наблюдатель обязан видеть и второй пул: leastPing без замеров молчит
    if len(proxy_outbounds) > 1 or stream_pool:
        cfg.update(build_burst_observatory(proxy_outbounds + streaming_outbounds))

    routing = {
        "domainStrategy": setting("routing.domain_strategy", "IPOnDemand"),
        "rules": build_rules(proxy_outbounds, stream_enabled=bool(stream_pool)),
    }

    # Пул стриминга создаётся и при одном прокси в основном профиле: иначе
    # правило ссылалось бы на несуществующий балансировщик
    balancers = []
    if len(proxy_outbounds) > 1:
        balancers.append(build_balancer(proxy_outbounds))
    if stream_pool:
        balancers.append(build_balancer(stream_pool, tag=STREAMING_TAG,
                                       strategy=streaming_strategy()))
    if balancers:
        routing["balancers"] = balancers

    cfg["routing"] = routing

    print(f"  ✓ Сгенерировано {len(proxy_outbounds)} прокси", file=sys.stderr)
    if len(proxy_outbounds) > 1:
        print(f"  ✓ Балансировщик: {len(proxy_outbounds)} серверов (leastLoad)", file=sys.stderr)
        if stream_pool:
            source = "отдельный профиль" if streaming_outbounds else "основной профиль"
            print(f"  ✓ Игры и стриминг: {len(stream_pool)} серверов "
                  f"({streaming_strategy()}, {source})", file=sys.stderr)

    write_config(cfg, output_path)
    print(f"  ✓ Конфиг сохранён: {output_path}", file=sys.stderr)


# ============================================
#   ОСНОВНАЯ ФУНКЦИЯ
# ============================================

def parse_args():
    parser = argparse.ArgumentParser(description='Xray config generator for DietPi TProxy')
    parser.add_argument('--output', required=True, help='Куда записать config.json')
    parser.add_argument('--format', choices=['unified'], default='unified',
                        help='Формат входа. Поддерживается только unified '
                             '(вывод xray-sub-parser.py); опция оставлена для совместимости')
    return parser.parse_args()


def main():
    args = parse_args()

    try:
        data = json.load(sys.stdin)
    except Exception as e:
        log_error(f"[X] Не удалось разобрать входной JSON: {e}")
        sys.exit(1)

    if not isinstance(data, dict):
        log_error('[X] Ожидался объект {"hole": bool, "outbounds": [...]} '
                  'от xray-sub-parser.py')
        sys.exit(1)

    if data.get("remarks"):
        print(f"  → Профиль подписки: {data['remarks']}", file=sys.stderr)

    hole = bool(data.get("hole", False))
    proxy_outbounds = [normalize_outbound(ob) for ob in data.get("outbounds") or []]

    # Второй профиль подписки — пул игр и стриминга. Теги переименовываем:
    # в подписке обе группы называют серверы одинаково
    streaming_data = data.get("streaming") or {}
    streaming_outbounds = []
    if isinstance(streaming_data, dict):
        for ob in streaming_data.get("outbounds") or []:
            normalized = normalize_outbound(ob)
            normalized["tag"] = STREAM_PREFIX + str(normalized.get("tag", "proxy"))
            streaming_outbounds.append(normalized)
    if streaming_outbounds:
        print(f"  → Пул стриминга: {streaming_data.get('remarks', '')} "
              f"({len(streaming_outbounds)} прокси)", file=sys.stderr)

    if hole or not proxy_outbounds:
        if hole:
            print("  [!] Подписка истекла (сервер 'hole').", file=sys.stderr)
            reason = "expired"
        else:
            print("  [!] В профиле нет рабочих серверов "
                  "(лимит устройств или заглушки).", file=sys.stderr)
            reason = "no_proxies"
        print("  [!] Включаем DIRECT-режим (весь трафик напрямую).", file=sys.stderr)
        write_config(build_direct_config(), args.output)
        write_status("direct", 0, reason, data.get("remarks", ""))
        print(f"  ✓ DIRECT-конфиг сохранён: {args.output}", file=sys.stderr)
        return

    assemble_config(proxy_outbounds, args.output, streaming_outbounds)
    write_status("proxy", len(proxy_outbounds), "", data.get("remarks", ""))


if __name__ == "__main__":
    main()
