import base64
import gzip
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request


SERVER_LIST_FILE = "server_list.txt"
OVPN_DIR = "ovpn_configs"
SESSION_ID = "Y10i9B1FgDQ4uXRy6PT1e2XGoLr1aJma"

# ---------------------------------------------------------------------------
# Fallback repo settings (private repo, same GitHub account)
# ---------------------------------------------------------------------------
FALLBACK_REPO = "bhaylorina/Ripple"
FALLBACK_BRANCH = "main"
FALLBACK_PATH = "fallback_india.ovpn"
GITHUB_API = "https://api.github.com"

FALLBACK_CONTENTS_URL = (
    f"{GITHUB_API}/repos/{FALLBACK_REPO}/contents/"
    f"{urllib.parse.quote(FALLBACK_PATH, safe='/')}"
)

REMOTE_LINE_RE = re.compile(
    r"^[ \t]*remote[ \t]+(\S+)[ \t]+(\d+)(?:[ \t]+(\S+))?[ \t]*(?=\r?$)",
    re.MULTILINE | re.IGNORECASE,
)


class GitHubAPIError(RuntimeError):
    def __init__(self, status, detail):
        self.status = status
        super().__init__(f"GitHub API error {status}: {detail}")


def load_existing_servers(filepath):
    """server_list.txt se purane servers load karega taaki duplicate add na ho."""
    existing = set()
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                match = re.match(
                    r"^([\d\.]+):(\d+)\s*\|\s*Protocol:\s*(TCP|UDP)",
                    line,
                    re.IGNORECASE,
                )
                if match:
                    ip, port, proto = (
                        match.group(1),
                        match.group(2),
                        match.group(3).upper(),
                    )
                    existing.add(f"{ip}:{port}:{proto}")
    return existing


def build_ovpn_config(base_ovpn_text, ip, port, proto):
    """OpenVPN config ke andar proto (tcp/udp) aur port set karega."""
    proto_lower = proto.lower()
    updated = re.sub(
        r"^proto\s+\S+",
        f"proto {proto_lower}",
        base_ovpn_text,
        flags=re.MULTILINE,
    )
    updated = re.sub(
        r"^remote\s+\S+\s+\d+",
        f"remote {ip} {port}",
        updated,
        flags=re.MULTILINE,
    )
    return updated


def github_api_request(url, token, method="GET", payload=None):
    """GitHub REST API call using only Python stdlib."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "vpngate-india-collector",
    }
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(
        url,
        data=body,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise GitHubAPIError(exc.code, detail) from exc


def download_fallback_config(token):
    """fallback_india.ovpn ka current text aur sha laata hai."""
    url = FALLBACK_CONTENTS_URL
    if FALLBACK_BRANCH:
        url += "?ref=" + urllib.parse.quote(FALLBACK_BRANCH)

    info = github_api_request(url, token)
    if info.get("type") != "file" or info.get("encoding") != "base64":
        raise RuntimeError("Unexpected GitHub contents API response for fallback file")

    content = base64.b64decode(info["content"]).decode("utf-8")
    return content, info["sha"]


def add_remotes_at_last(ovpn_text, remotes):
    """
    Naye remote lines ko existing remote block ke sabse last me add karta hai.
    Same ip/port/proto pehle se ho toh skip karta hai.
    """
    proto_match = re.search(
        r"^[ \t]*proto[ \t]+(tcp|udp)\b",
        ovpn_text,
        re.MULTILINE | re.IGNORECASE,
    )
    default_proto = proto_match.group(1).lower() if proto_match else "udp"

    existing = set()
    last_remote_end = None
    for match in REMOTE_LINE_RE.finditer(ovpn_text):
        host = match.group(1)
        port = match.group(2)
        proto = (match.group(3) or default_proto).lower()
        existing.add((host, port, proto))
        last_remote_end = match.end()

    new_lines = []
    for host, port, proto in remotes:
        key = (host, str(port), proto.lower())
        if key in existing:
            continue
        existing.add(key)
        new_lines.append(f"remote {host} {port} {proto.lower()}")

    if not new_lines:
        return ovpn_text, []

    # File ka line ending detect karo (LF / CRLF)
    line_ending = "\r\n" if "\r\n" in ovpn_text else "\n"
    block = line_ending + line_ending.join(new_lines)

    # Normal case: last remote line ke turant baad insert karo.
    if last_remote_end is not None:
        return (
            ovpn_text[:last_remote_end] + block + ovpn_text[last_remote_end:],
            new_lines,
        )

    # File me koi remote line nahi hai: proto line ke baad insert karo.
    proto_line = re.search(
        r"^[ \t]*proto[ \t]+\S+[ \t]*(?=\r?$)",
        ovpn_text,
        re.MULTILINE | re.IGNORECASE,
    )
    if proto_line:
        insert_at = proto_line.end()
        return (
            ovpn_text[:insert_at] + block + ovpn_text[insert_at:],
            new_lines,
        )

    # Kuch bhi nahi mila toh file ke start me daal do.
    return line_ending.join(new_lines) + line_ending + ovpn_text, new_lines


def push_remotes_to_fallback(remotes):
    """Discovered India servers ke remote lines fallback repo me commit karta hai."""
    token = (
        os.environ.get("FALLBACK_PAT")
        or os.environ.get("FALLBACK_TOKEN")
        or os.environ.get("GH_PAT")
    )
    if not token:
        print(
            "\n⚠️ FALLBACK_PAT/GH_PAT set nahi hai — fallback_india.ovpn update skip.\n"
            "   Ripple repo par Contents: Read and write access wala PAT secret me set karo."
        )
        return

    if not remotes:
        print("\n⚠️ Fallback me push karne ke liye koi India remote address nahi mila.")
        return

    for attempt in range(1, 4):
        try:
            old_text, sha = download_fallback_config(token)
            new_text, added_lines = add_remotes_at_last(old_text, remotes)

            if not added_lines:
                print(
                    "\n✅ fallback_india.ovpn me sab discovered remote addresses "
                    "pehle se maujood hain."
                )
                return

            payload = {
                "message": f"Add {len(added_lines)} India VPN remote(s)",
                "content": base64.b64encode(new_text.encode("utf-8")).decode("ascii"),
                "sha": sha,
                "branch": FALLBACK_BRANCH,
            }
            github_api_request(
                FALLBACK_CONTENTS_URL,
                token,
                method="PUT",
                payload=payload,
            )

            print(
                f"\n✅ {FALLBACK_REPO}/{FALLBACK_PATH} "
                f"({FALLBACK_BRANCH}) update ho gaya:"
            )
            for line in added_lines:
                print(f"   + {line}")
            return

        except GitHubAPIError as exc:
            if exc.status == 409 and attempt < 3:
                print("⏳ Fallback file beech me change hui, retry kar raha hoon...")
                time.sleep(2 * attempt)
                continue
            if exc.status in (401, 403, 404):
                print(
                    "❌ GitHub ne update reject kiya. FALLBACK_PAT valid hai aur "
                    "Ripple repo par Contents: Read and write access hai, ye check karo."
                )
            raise


def fetch_and_filter_india(url):
    print(f"Fetching data via cURL from: {url}...")

    os.makedirs(OVPN_DIR, exist_ok=True)
    if not os.path.exists(SERVER_LIST_FILE):
        open(SERVER_LIST_FILE, "w", encoding="utf-8").close()

    command = [
        "curl",
        "--http2",
        "-sL",
        "-X",
        "GET",
        url,
        "-H",
        "User-Agent: okhttp/4.12.0",
        "-H",
        "Accept-Encoding: gzip",
        "-H",
        f"vpngate-sessionid: {SESSION_ID}",
    ]

    try:
        result = subprocess.run(command, capture_output=True, check=True)
        raw_data = result.stdout

        if raw_data.startswith(b"\x1f\x8b"):
            print("Decompressing gzip data...")
            raw_data = gzip.decompress(raw_data)

        raw_text = raw_data.decode("utf-8", errors="ignore")
        raw_text = (
            raw_text.replace("<br>", "\n")
            .replace("<br/>", "\n")
            .replace("\r\n", "\n")
        )

        india_lines = [
            line.strip()
            for line in raw_text.split("\n")
            if ",india," in line.lower()
        ]

        if not india_lines:
            print("\n⚠️ Found 0 India servers in the current CSV.")
            return

        existing_servers = load_existing_servers(SERVER_LIST_FILE)
        discovered_servers = []

        for line in india_lines:
            parts = line.split(",")
            if len(parts) < 15:
                continue

            hostname = parts[0]
            ip = parts[1]
            ping = parts[3]
            country = parts[5]

            b64_idx = 14
            for idx, part in enumerate(parts):
                if len(part) > 200:
                    b64_idx = idx
                    break

            b64_ovpn = parts[b64_idx]
            extra_cols = parts[b64_idx + 1:]

            ovpn_text = ""
            try:
                missing_padding = len(b64_ovpn) % 4
                if missing_padding:
                    b64_ovpn += "=" * (4 - missing_padding)
                ovpn_text = base64.b64decode(b64_ovpn).decode(
                    "utf-8", errors="ignore"
                )
            except Exception:
                pass

            ovpn_proto_match = re.search(
                r"^proto\s+(tcp|udp)", ovpn_text, re.MULTILINE | re.IGNORECASE
            )
            ovpn_remote_match = re.search(
                r"^remote\s+\S+\s+(\d+)", ovpn_text, re.MULTILINE | re.IGNORECASE
            )
            ovpn_proto = (
                ovpn_proto_match.group(1).upper() if ovpn_proto_match else "TCP"
            )
            ovpn_port = ovpn_remote_match.group(1) if ovpn_remote_match else None

            tcp_port = (
                extra_cols[0]
                if len(extra_cols) > 0
                and extra_cols[0].isdigit()
                and int(extra_cols[0]) > 0
                else None
            )
            udp_port = (
                extra_cols[1]
                if len(extra_cols) > 1
                and extra_cols[1].isdigit()
                and int(extra_cols[1]) > 0
                else None
            )

            if not tcp_port and ovpn_proto == "TCP":
                tcp_port = ovpn_port
            if not udp_port and ovpn_proto == "UDP":
                udp_port = ovpn_port

            if tcp_port:
                discovered_servers.append({
                    "hostname": hostname,
                    "country": country,
                    "ip": ip,
                    "port": tcp_port,
                    "proto": "TCP",
                    "ping": ping,
                    "ovpn": (
                        build_ovpn_config(ovpn_text, ip, tcp_port, "TCP")
                        if ovpn_text
                        else ""
                    ),
                })

            if udp_port:
                discovered_servers.append({
                    "hostname": hostname,
                    "country": country,
                    "ip": ip,
                    "port": udp_port,
                    "proto": "UDP",
                    "ping": ping,
                    "ovpn": (
                        build_ovpn_config(ovpn_text, ip, udp_port, "UDP")
                        if ovpn_text
                        else ""
                    ),
                })

        print(f"\n✅ Found {len(discovered_servers)} India server(s) in CSV!\n")

        added_count = 0
        skipped_count = 0

        with open(SERVER_LIST_FILE, "a", encoding="utf-8") as list_file:
            for i, srv in enumerate(discovered_servers, 1):
                key = f"{srv['ip']}:{srv['port']}:{srv['proto']}"
                ovpn_filename = os.path.join(
                    OVPN_DIR,
                    f"india_{srv['ip']}_{srv['proto'].lower()}_{srv['port']}.ovpn",
                )

                if key in existing_servers:
                    status_msg = f"⏭️ Duplicate skipped (Already in {SERVER_LIST_FILE})"
                    skipped_count += 1
                else:
                    entry_line = (
                        f"{srv['ip']}:{srv['port']} | "
                        f"Protocol: {srv['proto']} | "
                        f"Host: {srv['hostname']} | "
                        f"Country: {srv['country']} | "
                        f"Ping: {srv['ping']}ms\n"
                    )
                    list_file.write(entry_line)
                    existing_servers.add(key)
                    status_msg = f"➕ Added to {SERVER_LIST_FILE}"
                    added_count += 1

                    if srv["ovpn"]:
                        with open(
                            ovpn_filename, "w", encoding="utf-8"
                        ) as ovpn_file:
                            ovpn_file.write(srv["ovpn"])

                print("=" * 50)
                print(f"Server #{i} : {srv['hostname']}")
                print(f"Country   : {srv['country']}")
                print(f"IP Address: {srv['ip']}")
                print(f"Port      : {srv['port']}")
                print(f"Protocol  : {srv['proto']}")
                print(f"Ping      : {srv['ping']} ms")
                print(f"Status    : {status_msg}")

        print("=" * 50)
        print(
            f"\n📄 Summary: {len(discovered_servers)} found | "
            f"{added_count} new added | "
            f"{skipped_count} duplicates skipped | "
            f"{len(existing_servers)} total in '{SERVER_LIST_FILE}'"
        )

        # Jo bhi server endpoint mila hai (TCP ya UDP), wahi fallback me push karo.
        fallback_remotes = [
            (srv["ip"], srv["port"], srv["proto"].lower())
            for srv in discovered_servers
        ]
        push_remotes_to_fallback(fallback_remotes)

    except subprocess.CalledProcessError as e:
        print(f"❌ cURL command failed: {e}")
    except Exception as e:
        print(f"❌ An error occurred during processing: {e}")


if __name__ == "__main__":
    target_url = "https://v.abpvn.com/api/udp-v2/"
    fetch_and_filter_india(target_url)
