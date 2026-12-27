#!/bin/sh
set -eu

out=$1
test "$(dpkg --print-architecture)" = i386
test -d "$out"
test -z "$(find "$out" -mindepth 1 -print -quit)"

# Use Bookworm's signed i386 archive so the bundled tools do not require
# a newer glibc than the distribution used by the Linux x86 tests.
sources=$(mktemp)
trap 'rm -f "$sources"' EXIT
apt() {
    apt-get -o Dir::Etc::sourcelist="$sources" -o Dir::Etc::sourceparts=- -o Acquire::Retries=3 "$@"
}
write_source() {
    # The slim image can already have a libc6 update from bookworm-security.
    # libc6-dev must come from the same version as the installed runtime.
    cat > "$sources" <<EOF
deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] $1://deb.debian.org/debian bookworm main
deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] $1://deb.debian.org/debian bookworm-updates main
deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] $1://deb.debian.org/debian-security bookworm-security main
EOF
}
export DEBIAN_FRONTEND=noninteractive
# The slim builder omits CA roots. Use signed apt metadata to get them before
# fetching the larger compiler packages over HTTPS.
if [ ! -s /etc/ssl/certs/ca-certificates.crt ]; then
    write_source http
    apt update -qq
    apt install -y --no-install-recommends ca-certificates
fi
write_source https
apt update -qq
apt install -y --no-install-recommends clang-19 lld-19 patchelf

llvm=/usr/lib/llvm-19/bin
install -d "$out/bin" "$out/lib/clang" "$out/licenses"
install -m755 "$llvm/clang" "$out/bin/clang"
install -m755 "$llvm/lld" "$out/bin/ld.lld"
cp -aL "$("$llvm/clang" -print-resource-dir)" "$out/lib/clang/"

copy_license() {
    cp -L "/usr/share/doc/$1/copyright" "$out/licenses/$1.txt"
}
for package in clang-19 lld-19 libclang-common-19-dev; do copy_license "$package"; done

# Bundle the dependency closure apart from the host's glibc and loader.
deps=$(ldd "$llvm/clang" "$llvm/lld")
if printf '%s\n' "$deps" | grep -F 'not found'; then exit 1; fi
printf '%s\n' "$deps" | awk '$2 == "=>" && $3 ~ /^\// { print $1, $3 }' | sort -u |
    while read -r soname lib; do
        case "$soname" in
            libc.so.*|libm.so.*|libdl.so.*|libpthread.so.*|librt.so.*) continue ;;
        esac
        cp -L -- "$lib" "$out/lib/$soname"
        # Debian's /lib symlink may differ from the pathname recorded by dpkg.
        owners=$(dpkg-query -S "$lib" 2>/dev/null || dpkg-query -S "$(readlink -f "$lib")")
        owner=$(printf '%s\n' "$owners" | awk -F ': ' 'NR == 1 {print $1}')
        copy_license "${owner%%:*}"
    done

# DT_RPATH also covers the copied libraries' transitive dependencies.
for executable in "$out/bin/clang" "$out/bin/ld.lld"; do
    patchelf --force-rpath --set-rpath '$ORIGIN/../lib' "$executable"
done
