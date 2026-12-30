#!/usr/bin/env bash
set -euo pipefail

ORAS_VERSION="${ORAS_VERSION:-1.5.0}"

case "$(uname -m)" in
  x86_64|amd64) arch="amd64" ;;
  aarch64|arm64) arch="arm64" ;;
  *)
    echo "::error::Unsupported architecture for oras: $(uname -m)"
    exit 1
    ;;
esac

base_url="https://github.com/oras-project/oras/releases/download/v${ORAS_VERSION}"
archive="oras_${ORAS_VERSION}_linux_${arch}.tar.gz"
checksums="oras_${ORAS_VERSION}_checksums.txt"
tmp_dir="$(mktemp -d)"

curl -fsSL --retry 5 --retry-delay 1 --retry-all-errors \
  "${base_url}/${archive}" -o "${tmp_dir}/${archive}"
curl -fsSL --retry 5 --retry-delay 1 --retry-all-errors \
  "${base_url}/${checksums}" -o "${tmp_dir}/${checksums}"

expected_line="$(grep -E "[[:space:]]${archive}$" "${tmp_dir}/${checksums}" || true)"
if [[ -z "$expected_line" ]]; then
  echo "::error::Checksum entry for '${archive}' not found in ${checksums}."
  exit 1
fi

(
  cd "$tmp_dir"
  printf '%s\n' "$expected_line" | sha256sum -c -
)

tar -xzf "${tmp_dir}/${archive}" -C "$tmp_dir" oras
chmod +x "${tmp_dir}/oras"
rm -f "${tmp_dir}/${archive}" "${tmp_dir}/${checksums}"

if [[ -n "${GITHUB_PATH:-}" ]]; then
  echo "${tmp_dir}" >> "$GITHUB_PATH"
fi
echo "Installed oras v${ORAS_VERSION} to ${tmp_dir}/oras"
