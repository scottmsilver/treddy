# Esp32Tap Rust toolchain — extends the SAME pinned ESP-IDF image the C++
# core and tools/qemu_smoke.sh already use, so that:
#   * esp-idf-sys builds against the container's IDF (v5.5.5-260-gdd8d7946bb4)
#     instead of vendoring a second, different IDF checkout;
#   * the esp-QEMU fork that runs the QEMU gates is present in the very
#     same image that produced the Rust one (pinned in step 5).
#
# Pinned inputs (change deliberately, never float):
#   base    espressif/idf:release-v5.5   (IDF v5.5.5-260-gdd8d7946bb4)
#   espup   v0.15.1
#   rust    1.90.0.0  (Espressif Xtensa fork — channel name "esp")
#   ldproxy 0.3.4
#   qemu    esp_develop_9.2.2_20261109 (Espressif release tarball, sha256-pinned)
FROM espressif/idf:release-v5.5

ARG ESPUP_VERSION=v0.15.1
ARG ESP_RUST_VERSION=1.90.0.0
ARG LDPROXY_VERSION=0.3.4

USER root
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        libuv1 pkg-config libudev-dev \
    && rm -rf /var/lib/apt/lists/*

ENV RUSTUP_HOME=/opt/rust/rustup \
    CARGO_HOME=/opt/rust/cargo
ENV PATH=/opt/rust/cargo/bin:$PATH

# 1. Upstream rustup + a stable host toolchain (needed to build the host
#    tools ldproxy/espflash; the Xtensa target itself comes from espup).
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
      | sh -s -- -y --default-toolchain stable --profile minimal --no-modify-path

# 2. espup installs the Espressif Xtensa rustc fork as toolchain "esp".
#    Xtensa is NOT in upstream rustc — this fork is mandatory for the
#    ESP32-S3 (LX7) target. RISC-V ESP chips would not need it.
RUN curl -sSfL \
      https://github.com/esp-rs/espup/releases/download/${ESPUP_VERSION}/espup-x86_64-unknown-linux-gnu \
      -o /usr/local/bin/espup \
    && chmod +x /usr/local/bin/espup \
    && espup install \
         --toolchain-version ${ESP_RUST_VERSION} \
         --targets esp32s3 \
         --std \
         --export-file /opt/rust/esp-export.sh \
    && rm -rf /opt/rust/cargo/registry/cache

# 3. ldproxy: esp-idf-sys links the final binary through the IDF's own
#    linker invocation; ldproxy is the shim cargo calls as the linker.
RUN cargo +stable install ldproxy --version ${LDPROXY_VERSION} --locked \
    && rm -rf /opt/rust/cargo/registry

# 4. PIN THE IDF TO AN IMMUTABLE TAG.
#
#    The espressif/idf:release-v5.5 tag is NOT pinned — it tracks the
#    release/v5.5 BRANCH. As shipped today it is v5.5.5-260-gdd8d7946bb4
#    (branch head, 2026-07-23), i.e. 260 commits past the v5.5.5 tag.
#
#    That drift is fatal to the Rust path: commit b70607c08b7 added the
#    field `unaligned_multi_block_rw_max_chunk_size` to `sdmmc_host_t`
#    (first tagged in v5.5.5), and esp-idf-hal 0.46.2's src/sd.rs builds
#    that struct with a Rust struct literal. Rust struct literals must be
#    exhaustive, so the crate fails to compile:
#        error[E0063]: missing field `unaligned_multi_block_rw_max_chunk_size`
#    `pub mod sd;` is NOT feature-gated, so the module cannot be turned off.
#
#    v5.5.4 (2026-03-24) is the newest tag that predates the field.
ARG IDF_REF=v5.5.4
RUN cd /opt/esp/idf \
    && git fetch --tags --depth=1 origin tag ${IDF_REF} 2>/dev/null || true \
    && git checkout --detach ${IDF_REF} \
    && git submodule update --init --recursive --depth=1 \
    && ./install.sh esp32s3 \
    && git describe --tags

#    Reuse that pinned IDF rather than letting esp-idf-sys clone its own.
#    This is what keeps the Rust image, the C++ image, and the QEMU gate
#    on ONE known IDF revision.
ENV ESP_IDF_TOOLS_INSTALL_DIR=fromenv \
    IDF_PATH=/opt/esp/idf \
    LIBCLANG_PATH=/opt/rust/rustup/toolchains/esp/xtensa-esp32-elf-clang/esp-19.1.2_20250225/esp-clang/lib

# 5. PIN QEMU TO A RELEASE THAT CARRIES THE CROSS-vCPU TLB FLUSH FIX.
#
#    The base image's qemu-xtensa floats with the release-v5.5 tag (it held
#    esp_develop_9.2.2_20260417). That build flushes one vCPU's softmmu TLB
#    from ANOTHER vCPU's thread whenever the guest changes a flash-cache MMU
#    entry (every esp_partition_mmap/munmap), freeing a table the other vCPU
#    is still using: intermittent host SIGSEGV / heap corruption, worse under
#    parallel runs (bd precor-9_3x-l012). Fixed upstream by espressif/qemu
#    1bfac25 "system/physmem: flush a TLB on the thread that owns it",
#    first released in esp-develop-9.2.2-20261109.
#
#    Install that exact tarball, checked against its published sha256, and
#    link it by its explicit path (a `qemu-xtensa/*` glob would still pick
#    the base image's older build, which sorts first). Checking the IDF out
#    at v5.5.4 also makes export.sh drop qemu-xtensa from PATH, so the
#    /usr/local/bin link is what every QEMU gate runs.
ARG QEMU_RELEASE=esp-develop-9.2.2-20261109
ARG QEMU_VERSION=esp_develop_9.2.2_20261109
ARG QEMU_SHA256=fbc3bffa9fa71192847969a627a584aabe2e86d85bed4902a096ff06c2b8a815
RUN curl -sSfL -o /tmp/qemu-xtensa.tar.xz \
      "https://github.com/espressif/qemu/releases/download/${QEMU_RELEASE}/qemu-xtensa-softmmu-${QEMU_VERSION}-x86_64-linux-gnu.tar.xz" \
    && echo "${QEMU_SHA256}  /tmp/qemu-xtensa.tar.xz" | sha256sum -c - \
    && mkdir -p "/opt/esp/tools/qemu-xtensa/${QEMU_VERSION}" \
    && tar -C "/opt/esp/tools/qemu-xtensa/${QEMU_VERSION}" -xJf /tmp/qemu-xtensa.tar.xz \
    && rm -f /tmp/qemu-xtensa.tar.xz \
    && ln -sf "/opt/esp/tools/qemu-xtensa/${QEMU_VERSION}/qemu/bin/qemu-system-xtensa" \
        /usr/local/bin/qemu-system-xtensa \
    && qemu-system-xtensa --version | head -1 \
    && qemu-system-xtensa --version | grep -qF "(${QEMU_VERSION})"

RUN chmod -R a+rwX /opt/rust
USER root
WORKDIR /project
