#!/usr/bin/env python3
import argparse, glob, os, re, shutil, subprocess, urllib.request

NL = chr(10)
TAB = chr(9)
CR = chr(13)
BS = chr(92)

KSU_VERSION_BASE = 40000
KSU_VERSION_OFFSET = 2815
KSU_PACKAGE_NAME = "com.sukisu.ultra"


def run(cmd, cwd=None, check=True, capture=False):
    print("+", " ".join(cmd))
    return subprocess.run(cmd, cwd=cwd, check=check, text=True, capture_output=capture)


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def write(p, s):
    with open(p, "w", encoding="utf-8") as f:
        f.write(s)


def compute_sukisu_version(ksu_dir, branch):
    short_sha = run(["git", "rev-parse", "--short=8", "HEAD"], cwd=ksu_dir, capture=True).stdout.strip()
    commit_count = None
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/SukiSU-Ultra/SukiSU-Ultra/commits?sha=main&per_page=1",
            method="HEAD", headers={"User-Agent": "houji-builder"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            link = resp.headers.get("Link", "")
            for part in link.split(","):
                if "last" in part:
                    m = re.search(r"page=([0-9]+)>", part)
                    if m:
                        commit_count = int(m.group(1))
    except Exception as exc:
        print("Warning: GitHub API fallback", exc)
    if commit_count is None:
        res = run(["git", "rev-list", "--count", "HEAD"], cwd=ksu_dir, check=False, capture=True)
        cnt = int(res.stdout.strip()) if res.returncode == 0 and res.stdout.strip().isdigit() else 0
        commit_count = cnt if cnt > 100 else 4005
    return KSU_VERSION_BASE + commit_count - KSU_VERSION_OFFSET, "v4.3.0-" + short_sha + "@" + branch


def wire_kernelsu(common_dir, ksu_dir, ksu_version, ksu_version_full):
    dst = os.path.join(common_dir, "drivers", "kernelsu")
    if os.path.exists(dst):
        shutil.rmtree(dst)
    shutil.copytree(os.path.join(ksu_dir, "kernel"), dst, symlinks=False)

    mk = os.path.join(common_dir, "drivers", "Makefile")
    t = read(mk)
    if "kernelsu/" not in t:
        if not t.endswith(NL):
            t += NL
        t += "obj-$(CONFIG_KSU) += kernelsu/" + NL
        write(mk, t)

    kc = os.path.join(common_dir, "drivers", "Kconfig")
    t = read(kc)
    if "drivers/kernelsu/Kconfig" not in t:
        i = t.rfind("endmenu")
        if i == -1:
            raise RuntimeError("drivers/Kconfig missing endmenu")
        t = t[:i] + 'source "drivers/kernelsu/Kconfig"' + NL + NL + t[i:]
        write(kc, t)

    uapi_dir = os.path.join(dst, "uapi_hdrs")
    hdr_tmp = "/tmp/houji_uapi_hdr_build"
    shutil.rmtree(hdr_tmp, ignore_errors=True)
    os.makedirs(hdr_tmp, exist_ok=True)
    run(["make", "-C", common_dir, "ARCH=arm64", "O=" + hdr_tmp,
         "INSTALL_HDR_PATH=" + uapi_dir, "headers_install"])
    shutil.rmtree(hdr_tmp, ignore_errors=True)
    if not os.path.isfile(os.path.join(uapi_dir, "include", "linux", "unistd.h")):
        raise FileNotFoundError("headers_install failed")

    kmk = os.path.join(dst, "Makefile")
    t = read(kmk)
    old = "KSU_UAPI_INC := $(objtree)/usr/include"
    new = ("KSU_UAPI_INC := $(if $(wildcard $(objtree)/usr/include/linux/unistd.h),"
           "$(objtree)/usr/include,$(KSU_KERNEL_DIR)/uapi_hdrs/include)")
    if old not in t:
        raise RuntimeError("KSU_UAPI_INC line not found")
    t = t.replace(old, new, 1)
    old_cmd = "      cmd_ksu_runner = $(CC) $(KSU_RUNNER_CFLAGS) -c -o $@.o $< && " + BS
    new_cmd = "      cmd_ksu_runner = mkdir -p $(dir $@) && $(CC) $(KSU_RUNNER_CFLAGS) -c -o $@.o $< && " + BS
    t = t.replace(old_cmd, new_cmd, 1)
    anchor = "ccflags-y += -DKSU_VERSION=$(KSU_VERSION)"
    if anchor not in t:
        raise RuntimeError("KSU_VERSION ccflags not found")
    pin = ("KSU_VERSION := " + str(ksu_version) + NL +
           "KSU_VERSION_FULL := " + ksu_version_full + NL +
           "KSU_PACKAGE_NAME := " + KSU_PACKAGE_NAME + NL)
    t = t.replace(anchor, pin + anchor, 1)
    write(kmk, t)


def apply_susfs(common_dir, susfs_dir):
    kp = os.path.join(susfs_dir, "kernel_patches")
    for src in glob.glob(os.path.join(kp, "fs", "*")):
        shutil.copy2(src, os.path.join(common_dir, "fs", os.path.basename(src)))
    for src in glob.glob(os.path.join(kp, "include", "linux", "*")):
        shutil.copy2(src, os.path.join(common_dir, "include", "linux", os.path.basename(src)))

    patch = os.path.join(kp, "50_add_susfs_in_gki-android14-6.1.patch")
    tmp = "/tmp/50_susfs_prepared.patch"
    write(tmp, read(patch).replace(CR + NL, NL))
    run(["git", "apply", "--check", tmp], cwd=common_dir)
    run(["git", "apply", tmp], cwd=common_dir)

    p = os.path.join(common_dir, "security", "selinux", "selinuxfs.c")
    t = read(p)
    call = TAB + "susfs_security_compute_av_user(state, ssid, tsid, tclass, &avd);" + NL
    if t.count(call) != 1:
        raise RuntimeError("selinuxfs.c susfs call not found exactly once")
    write(p, t.replace(call, call + TAB + "avd.seqno = 1;" + NL, 1))

    ver = "unknown"
    for line in read(os.path.join(common_dir, "include", "linux", "susfs.h")).split(NL):
        if line.startswith("#define") and "SUSFS_VERSION" in line and chr(34) in line:
            ver = line.split(chr(34))[1]
            break
    return ver


def configure_kernel(common_dir):
    p = os.path.join(common_dir, "arch", "arm64", "configs", "gki_defconfig")
    cfg = read(p)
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
    if not cfg.endswith(NL):
        cfg += NL
    write(p, cfg + add)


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
    print("SukiSU:", v, vfull)
    wire_kernelsu(common, ksu, v, vfull)
    sv = apply_susfs(common, susfs)
    print("SUSFS:", sv)
    configure_kernel(common)

    env = os.environ.get("GITHUB_ENV")
    if env:
        with open(env, "a", encoding="utf-8") as f:
            f.write("KSU_VERSION=" + str(v) + NL + "KSU_VERSION_FULL=" + vfull + NL + "SUSFS_VERSION=" + sv + NL)


if __name__ == "__main__":
    main()
