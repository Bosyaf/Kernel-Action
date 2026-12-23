#!/usr/bin/env python3
import argparse, glob, os, re, shutil, subprocess, urllib.request

KSU_VERSION_BASE = 40000
KSU_VERSION_OFFSET = 2815
KSU_PACKAGE_NAME = "com.sukisu.ultra"


def run(cmd, cwd=None, check=True, capture=False):
    print("+", " ".join(cmd))
    return subprocess.run(cmd, cwd=cwd, check=check, text=True, capture_output=capture)


def compute_sukisu_version(ksu_dir, branch):
    short_sha = run(["git", "rev-parse", "--short=8", "HEAD"], cwd=ksu_dir, capture=True).stdout.strip()
    commit_count = None
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/SukiSU-Ultra/SukiSU-Ultra/commits?sha=main&per_page=1",
            method="HEAD", headers={"User-Agent": "houji-builder"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            m = re.search(r"page=(d+)>;s*rel=["']last["']", resp.headers.get("Link", ""), re.I)
            if m:
                commit_count = int(m.group(1))
    except Exception as exc:
        print(f"Warning: GitHub API fallback ({exc})")
    if commit_count is None:
        res = run(["git", "rev-list", "--count", "HEAD"], cwd=ksu_dir, check=False, capture=True)
        cnt = int(res.stdout.strip()) if res.returncode == 0 and res.stdout.strip().isdigit() else 0
        commit_count = cnt if cnt > 100 else 4005
    return KSU_VERSION_BASE + commit_count - KSU_VERSION_OFFSET, f"v4.3.0-{short_sha}@{branch}"


def wire_kernelsu(common_dir, ksu_dir, ksu_version, ksu_version_full):
    dst = os.path.join(common_dir, "drivers", "kernelsu")
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(os.path.join(ksu_dir, "kernel"), dst, symlinks=False)

    mk = os.path.join(common_dir, "drivers", "Makefile")
    t = open(mk, encoding="utf-8").read()
    if "kernelsu/" not in t:
        t += ("" if t.endswith("
") else "
") + "obj-$(CONFIG_KSU) += kernelsu/
"
        open(mk, "w", encoding="utf-8", newline="
").write(t)

    kc = os.path.join(common_dir, "drivers", "Kconfig")
    t = open(kc, encoding="utf-8").read()
    if "drivers/kernelsu/Kconfig" not in t:
        i = t.rfind("endmenu")
        if i == -1:
            raise RuntimeError("drivers/Kconfig missing endmenu")
        t = t[:i] + 'source "drivers/kernelsu/Kconfig"

' + t[i:]
        open(kc, "w", encoding="utf-8", newline="
").write(t)

    uapi_dir = os.path.join(dst, "uapi_hdrs")
    hdr_tmp = "/tmp/houji_uapi_hdr_build"
    shutil.rmtree(hdr_tmp, ignore_errors=True)
    os.makedirs(hdr_tmp, exist_ok=True)
    run(["make", "-C", common_dir, "ARCH=arm64", f"O={hdr_tmp}",
         f"INSTALL_HDR_PATH={uapi_dir}", "headers_install"])
    shutil.rmtree(hdr_tmp, ignore_errors=True)
    if not os.path.isfile(os.path.join(uapi_dir, "include", "linux", "unistd.h")):
        raise FileNotFoundError("headers_install failed")

    kmk = os.path.join(dst, "Makefile")
    t = open(kmk, encoding="utf-8").read()
    old = "KSU_UAPI_INC := $(objtree)/usr/include"
    new = ("KSU_UAPI_INC := $(if $(wildcard $(objtree)/usr/include/linux/unistd.h),"
           "$(objtree)/usr/include,$(KSU_KERNEL_DIR)/uapi_hdrs/include)")
    if old not in t:
        raise RuntimeError("KSU_UAPI_INC line not found")
    t = t.replace(old, new, 1)
    old_cmd = "      cmd_ksu_runner = $(CC) $(KSU_RUNNER_CFLAGS) -c -o $@.o $< && \\"
    new_cmd = "      cmd_ksu_runner = mkdir -p $(dir $@) && $(CC) $(KSU_RUNNER_CFLAGS) -c -o $@.o $< && \\"
    t = t.replace(old_cmd, new_cmd, 1)
    anchor = "ccflags-y += -DKSU_VERSION=$(KSU_VERSION)"
    if anchor not in t:
        raise RuntimeError("KSU_VERSION ccflags not found")
    pin = (f"KSU_VERSION := {ksu_version}
KSU_VERSION_FULL := {ksu_version_full}
"
           f"KSU_PACKAGE_NAME := {KSU_PACKAGE_NAME}
")
    t = t.replace(anchor, pin + anchor, 1)
    open(kmk, "w", encoding="utf-8", newline="
").write(t)


def apply_susfs(common_dir, susfs_dir):
    kp = os.path.join(susfs_dir, "kernel_patches")
    for src in glob.glob(os.path.join(kp, "fs", "*")):
        shutil.copy2(src, os.path.join(common_dir, "fs", os.path.basename(src)))
    for src in glob.glob(os.path.join(kp, "include", "linux", "*")):
        shutil.copy2(src, os.path.join(common_dir, "include", "linux", os.path.basename(src)))

    patch = os.path.join(kp, "50_add_susfs_in_gki-android14-6.1.patch")
    tmp = "/tmp/50_susfs_prepared.patch"
    open(tmp, "w", encoding="utf-8", newline="
").write(open(patch, encoding="utf-8").read().replace("
", "
"))
    run(["git", "apply", "--check", tmp], cwd=common_dir)
    run(["git", "apply", tmp], cwd=common_dir)

    p = os.path.join(common_dir, "security", "selinux", "selinuxfs.c")
    t = open(p, encoding="utf-8").read()
    call = "\tsusfs_security_compute_av_user(state, ssid, tsid, tclass, &avd);
"
    if t.count(call) != 1:
        raise RuntimeError("selinuxfs.c susfs call not found exactly once")
    open(p, "w", encoding="utf-8", newline="
").write(t.replace(call, call + "\tavd.seqno = 1;
", 1))

    h = open(os.path.join(common_dir, "include", "linux", "susfs.h"), encoding="utf-8").read()
    m = re.search(r'^#defines+SUSFS_VERSIONs+"([^"]+)"', h, re.M)
    return m.group(1) if m else "unknown"


def configure_kernel(common_dir):
    p = os.path.join(common_dir, "arch", "arm64", "configs", "gki_defconfig")
    cfg = open(p, encoding="utf-8").read()
    add = """
# SukiSU (builtin) + SuSFS
CONFIG_KSU=y
CONFIG_KSU_FEATURE_ADBROOT=y
# CONFIG_KSU_DEBUG is not set
# CONFIG_KPM is not set
CONFIG_KSU_SUSFS=y
CONFIG_KSU_SUSFS_SUS_PATH=y
CONFIG_KSU_SUSFS_SUS_MOUNT=y
CONFIG_KSU_SUSFS_SUS_KSTAT=y
CONFIG_KSU_SUSFS_SPOOF_UNAME=y
# CONFIG_KSU_SUSFS_ENABLE_LOG is not set
CONFIG_KSU_SUSFS_HIDE_KSU_SUSFS_SYMBOLS=y
CONFIG_KSU_SUSFS_SPOOF_CMDLINE_OR_BOOTCONFIG=y
CONFIG_KSU_SUSFS_OPEN_REDIRECT=y
CONFIG_KSU_SUSFS_SUS_MAP=y
CONFIG_KSU_SUSFS_PRIORITY_UID_FILTER=y
CONFIG_OVERLAY_FS=y
CONFIG_TMPFS_XATTR=y
CONFIG_TMPFS_POSIX_ACL=y
"""
    if not cfg.endswith("
"):
        cfg += "
"
    open(p, "w", encoding="utf-8", newline="
").write(cfg + add)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--ksu-branch", default="builtin")
    a = ap.parse_args()
    ws = os.path.abspath(a.workspace)
    common = os.path.join(ws, "common")
    ksu = os.path.join(ws, "upstream", "SukiSU-Ultra")
    susfs = os.path.join(ws, "upstream", "susfs4ksu")

    v, vfull = compute_sukisu_version(ksu, a.ksu_branch)
    print(f"SukiSU: {v} ({vfull})")
    wire_kernelsu(common, ksu, v, vfull)
    sv = apply_susfs(common, susfs)
    print(f"SUSFS: {sv}")
    configure_kernel(common)

    env = os.environ.get("GITHUB_ENV")
    if env:
        with open(env, "a", encoding="utf-8") as f:
            f.write(f"KSU_VERSION={v}
KSU_VERSION_FULL={vfull}
SUSFS_VERSION={sv}
")


if __name__ == "__main__":
    main()
