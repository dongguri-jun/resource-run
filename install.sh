#!/bin/sh
# resource-run v0.3.1 · macOS / Apple Silicon
set -eu

install_resource() {
    PATH=/usr/bin:/bin:/usr/sbin:/sbin
    export PATH
    if [ "$(uname -s)" != Darwin ] || [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" != 1 ]; then
        echo 'This installer requires a Mac with Apple silicon.' >&2
        return 1
    fi
    case "${HOME:-}" in
        /*) ;;
        *) echo 'Set HOME to the absolute path of your home directory.' >&2; return 1 ;;
    esac
    bindir="$HOME/.local/bin"
    dest="$bindir/resource"
    mkdir -p "$bindir"
    tmp=$(mktemp -d "$bindir/.resource-install.XXXXXXXX")
    trap 'rm -rf "$tmp"' EXIT
    trap 'exit 1' HUP INT TERM
    url='https://github.com/dongguri-jun/resource-run/releases/download/v0.3.1/resource-run-v0.3.1-macos-arm64.tar.gz'
    sha='591f4c19a4828a839d507dfe74e0b1b2dc076e65355e42334f934cc7b8a9b6a1'
    curl --proto '=https' --proto-redir '=https' -fsSL --retry 2 "$url" -o "$tmp/release.tar.gz"
    (cd "$tmp" && printf '%s  release.tar.gz\n' "$sha" | shasum -a 256 -c - >/dev/null) || {
        echo 'SHA-256 verification failed. Installation stopped.' >&2
        return 1
    }
    tar -xOzf "$tmp/release.tar.gz" resource > "$tmp/resource"
    chmod 755 "$tmp/resource"
    codesign --verify "$tmp/resource"
    if [ -L "$dest" ] || [ -e "$dest" ]; then
        if [ -L "$dest" ] || [ ! -f "$dest" ] || ! cmp -s "$tmp/resource" "$dest"; then
            echo 'The installer left ~/.local/bin/resource unchanged. Back up and move the existing file before trying again.' >&2
            return 1
        fi
    else
        ln "$tmp/resource" "$dest"
    fi
    "$dest" --version
    echo 'Installed at ~/.local/bin/resource.'
    echo 'Run the following command to use resource in this terminal.'
    echo "export PATH=\"\$HOME/.local/bin:\$PATH\""
}

install_resource
