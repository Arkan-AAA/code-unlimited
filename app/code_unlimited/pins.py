"""Pinned upstream artifacts. Keep in sync with docs / release checks."""

REPO = "Arkan-AAA/code-unlimited"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}/main"

# --- usque (rootless Cloudflare WARP client, http-proxy mode) ---------------
USQUE_VERSION = "5.0.0"
USQUE_BASE_URL = f"https://github.com/Diniboy1123/usque/releases/download/v{USQUE_VERSION}"
USQUE_ASSET = f"usque_{USQUE_VERSION}_{{platform}}.zip"
USQUE_SHA256 = {
    "linux_amd64": "5a59df1db181e4bb3b8f362534c033d5a547477656c231b6bea906b01ce7be72",
    "linux_arm64": "8139041c0eaf372c2dd5408c3be0bfee56b736d50aba4d03ef1856b135783531",
    "windows_amd64": "0d0f9d9083386a3e73922839d9ade8bcdd1347d12534a5b944e1850865484dd3",
    "windows_arm64": "8c20edf97429bc94991bacb95f8569d3869a3b840078b7d1bcce5b6a2ba924f7",
}

# --- embeddable CPython for Windows -----------------------------------------
PYTHON_VERSION = "3.13.9"
PYTHON_EMBED_URL = {
    "windows_amd64": f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip",
    "windows_arm64": f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-arm64.zip",
}
PYTHON_EMBED_SHA256 = {
    "windows_amd64": "91d828c2da3a029b41699e918674a0cb379c02cf20dab9c501306885f837402a",
    "windows_arm64": "cba392bd5c7aed68b26d1b523822cc3d80802c085481dfde79262ebfc7179d26",
}

# --- OpenCode CLI (latest official build, delivered over TLS from opencode.ai)
OPENCODE_LATEST_URL = "https://opencode.ai/update/api/latest/cli/opencode/{asset}"
OPENCODE_ASSET = {
    "linux_x64": "opencode-linux-x64.tar.gz",
    "linux_arm64": "opencode-linux-arm64.tar.gz",
    "windows_x64": "opencode-windows-x64.zip",
    "windows_arm64": "opencode-windows-arm64.zip",
}
