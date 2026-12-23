#!/usr/bin/env bash
# Run only in the CI job's scratch directory. Microsoft supplies a native
# macOS arm64 archive for 1.24.4. Use the Intel Sonoma bottles from
# Homebrew/homebrew-core@d7e3c5f07ae9812f38ec4b73f4d79ec4a9e2e5c9
# with protobuf 34.1 from 03816df135d3acdd66bed9450aba85743b39b6cf.
# QQ== is the anonymous public registry token.
set -euo pipefail
while read -r name sha; do
    curl -q -fsSL --retry 3 -H 'Authorization: Bearer QQ==' -o "$name.tgz" \
        "https://ghcr.io/v2/homebrew/core/$name/blobs/sha256:$sha"
    echo "$sha  $name.tgz" | shasum -a 256 -c -
    tar xzf "$name.tgz"
done <<'PACKAGES'
onnxruntime 1b060f94c8a7f06f2d5abc47f08e3f0638963ccc76d041028d45d056699f5965
onnx b35d01dba86afd9b5f7d93eb1823c7fd92d2ecbc71fb1bdcd38083977e681178
protobuf 06892ef0f54c26fbbca4a01e8620079b1b83bcce53a82ffe04f19290f7df35a2
re2 336269669bfd8cab867b5ea69d99706e2b73dc0fa796ac987f5ad665010735cf
abseil e26f9da379d1a093b080e00ce65f550a8c1568edc2d66eec623ec3938fe0ea5f
PACKAGES
mkdir lib
cp -P */*/lib/*.dylib lib/
