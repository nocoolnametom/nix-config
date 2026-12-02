###############################################################################
#
#  Bill - hardware and disk layout
#
#  Written by hand before the machine was installed, from the layout below.
#  After installing, compare with `nixos-generate-config --show-hardware-config`
#  and fold in anything it detects that is missing here (kernel modules, the
#  ESP's UUID if you'd rather use it than the label).
#
#  Framework Desktop, Ryzen AI Max+ PRO 495, 192 GB LPDDR5x-8533 unified memory,
#  two NVMe drives, 5 GbE (Realtek RTL8126, r8169 driver).
#
#  Disk layout: one btrfs filesystem across both drives, labelled "bree".
#  Data is striped (raid0) for model-load speed and the full combined size;
#  metadata is mirrored (raid1), so a bad metadata block can be repaired, but
#  losing either drive still loses the whole filesystem. Back up anything
#  that is not re-downloadable (models are).
#
#    drive 1: p1  1 GiB  vfat ESP, label BILLBOOT  -> /boot
#             p2  rest   btrfs member of "bree"
#    drive 2: p1  all    btrfs member of "bree"
#
#    subvolumes: root, root-blank (empty, read-only; root is reset to it on
#    every boot), home, nix, persist, log, ai-models
#
#  Install, from the NixOS installer (check the device names with `lsblk`):
#
#    D1=/dev/nvme0n1 D2=/dev/nvme1n1
#    parted -s $D1 -- mklabel gpt mkpart ESP fat32 1MiB 1GiB set 1 esp on mkpart bree 1GiB 100%
#    parted -s $D2 -- mklabel gpt mkpart bree 1MiB 100%
#    mkfs.fat -F 32 -n BILLBOOT ${D1}p1
#    mkfs.btrfs -L bree -d raid0 -m raid1 ${D1}p2 ${D2}p1
#    mount /dev/disk/by-label/bree /mnt
#    for s in root home nix persist log ai-models; do btrfs subvolume create /mnt/$s; done
#    btrfs subvolume snapshot -r /mnt/root /mnt/root-blank
#    # Quantized weights don't compress; skip the CPU work for that tree only
#    btrfs property set /mnt/ai-models compression none
#    umount /mnt
#    # then mount each subvolume under /mnt as below, /boot from BILLBOOT,
#    # generate the SSH host key into /mnt/persist/etc/ssh (see default.nix),
#    # and run nixos-install --flake .#bill
#
###############################################################################
{
  config,
  lib,
  pkgs,
  modulesPath,
  ...
}:
let
  btrfsOptions = subvol: [
    "subvol=${subvol}"
    "compress=zstd"
    "noatime"
  ];
  pool = "/dev/disk/by-label/bree";
in
{
  imports = [
    (modulesPath + "/installer/scan/not-detected.nix")
  ];

  # BIOS Updater through LVFS - Run `fwupdmgr update` to update firmware
  services.fwupd.enable = true;

  # Video Hardware (same ROCm userspace as barliman)
  hardware.amdgpu.initrd.enable = true;
  hardware.graphics.extraPackages = with pkgs.rocmPackages; [
    clr
    clr.icd
    rocblas
    rocrand
    rocsolver
    rocminfo
    rocm-runtime
    rocm-smi
    rpp
    pkgs.libdrm
  ];
  environment.variables.ROCM_PATH = "${pkgs.rocmPackages.clr}";

  boot.initrd.enable = true;
  boot.supportedFilesystems = [ "btrfs" ];
  boot.initrd.availableKernelModules = [
    "nvme"
    "xhci_pci"
    "thunderbolt"
    "usb_storage"
    "usbhid"
    "sd_mod"
  ];
  boot.kernelModules = [ "kvm-amd" ];

  fileSystems."/" = {
    device = pool;
    fsType = "btrfs";
    options = btrfsOptions "root";
  };
  fileSystems."/home" = {
    device = pool;
    fsType = "btrfs";
    options = btrfsOptions "home";
  };
  fileSystems."/nix" = {
    device = pool;
    fsType = "btrfs";
    options = btrfsOptions "nix";
    neededForBoot = true;
  };
  fileSystems."/persist" = {
    device = pool;
    fsType = "btrfs";
    options = btrfsOptions "persist";
    neededForBoot = true;
  };
  fileSystems."/var/log" = {
    device = pool;
    fsType = "btrfs";
    options = btrfsOptions "log";
    neededForBoot = true;
  };
  # Model weights. The subvolume itself has compression turned off (see the
  # install steps); the zstd mount option is filesystem-wide on btrfs.
  fileSystems."/var/lib/ai-models" = {
    device = pool;
    fsType = "btrfs";
    options = btrfsOptions "ai-models";
  };
  fileSystems."/boot" = {
    device = "/dev/disk/by-label/BILLBOOT";
    fsType = "vfat";
    options = [
      "fmask=0022"
      "dmask=0022"
    ];
    neededForBoot = true;
  };

  # No swap partition: compressed RAM swap is enough with 192 GB, and it
  # doesn't count against what the GPU may borrow.
  zramSwap = {
    enable = true;
    memoryPercent = 8;
  };

  networking.useDHCP = lib.mkDefault true;

  nixpkgs.hostPlatform = lib.mkDefault "x86_64-linux";
  hardware.cpu.amd.updateMicrocode = lib.mkDefault config.hardware.enableRedistributableFirmware;
}
