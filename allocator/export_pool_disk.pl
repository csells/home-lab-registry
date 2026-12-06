#!/usr/bin/perl
# Host-pool disk helper for the lease allocator, run as a forced SSH command
# through lease-pool-ssh. The operator pins the mode, guest-ID range and
# thin-pool storage in authorized_keys and sudoers; the client supplies only
# the request words, which are validated here.
#
#   inventory VMID
#       Lists the volumes VMID owns on the storage, from LVM itself.
#   read-dynamic LEASE UUID GENERATION VOLUME DISK_MIB
#       Streams the stopped guest's whole boot volume as gzip, holding the
#       Proxmox config lock until the stream closes.
use strict;
use warnings;
use Fcntl qw(O_RDONLY SEEK_END);
use POSIX qw(dup2);
use JSON::PP qw(encode_json);
use PVE::QemuConfig;
use PVE::QemuServer;
use PVE::Storage;

my ($mode, $first, $last, $store, @request) = @ARGV;
die "Invalid pool scope\n" unless defined $store && $mode =~ /^(inventory|read)$/ &&
    $first =~ /^[1-9][0-9]{2,8}$/ && $last =~ /^[1-9][0-9]{2,8}$/ && $first <= $last &&
    $last - $first < 64 && $store =~ /^[A-Za-z0-9-]+$/;

my $scfg = PVE::Storage::config();
my $spec = PVE::Storage::storage_config($scfg, $store);
die "Storage scope changed\n" unless ($spec->{type} eq 'lvmthin' || $spec->{type} eq 'zfspool') && !$spec->{shared};

sub pooled {
    my ($id) = @_;
    return defined $id && $id =~ /^[1-9][0-9]*$/ && $id >= $first && $id <= $last;
}

my $verb = shift(@request) // '';
if ($mode eq 'inventory') {
    my ($id) = @request;
    die "Invalid inventory request\n" unless $verb eq 'inventory' && @request == 1 && pooled($id);
    my $listing = PVE::Storage::vdisk_list($scfg, $store, $id);
    my @entries;
    for my $volume (@{$listing->{$store} // []}) {
        my $volid = $volume->{volid} // '';
        die "Unexpected scope volume\n" unless ($volume->{vmid} // '') eq $id &&
            $volid =~ /^\Q$store\E:vm-\Q$id\E-(?:disk-[0-9]+|cloudinit)$/;
        push @entries, { volid => $volid };
        die "Unexpected scope volume count\n" if @entries > 8;
    }
    print encode_json(\@entries), "\n";
    exit 0;
}

my ($lease, $uuid, $generation, $volume, $disk_mib) = @request;
my $guid = qr/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/;
die "Invalid capture lease identity\n" unless $verb eq 'read-dynamic' && @request == 5 &&
    $lease =~ /^[a-f0-9]{32}$/ && $uuid =~ /^$guid$/ && $generation =~ /^$guid$/ &&
    $disk_mib =~ /^[1-9][0-9]{0,7}$/ && $disk_mib % 1024 == 0;
my ($id) = $volume =~ /^\Q$store\E:vm-([0-9]+)-disk-[0-9]+$/;
die "Volume outside the enrolled pool\n" unless pooled($id);
my $bytes = $disk_mib * 1048576;
# The worker allows 20 seconds per GiB; the stream must finish inside that.
my $seconds = 180 + ($disk_mib / 1024) * 20;

PVE::QemuConfig->lock_config($id, sub {
    my $conf = PVE::QemuConfig->load_config($id);
    PVE::QemuConfig->check_lock($conf);
    die "Slot identity changed\n" unless ($conf->{name} // '') eq "lease-$lease"
        && !$conf->{template} && ($conf->{vmgenid} // '') eq $generation
        && ($conf->{smbios1} // '') =~ /(?:^|,)uuid=\Q$uuid\E(?:,|$)/
        && (split /,/, $conf->{scsi0} // '')[0] eq $volume &&
        grep { $_ eq 'size=' . ($disk_mib / 1024) . 'G' } split /,/, $conf->{scsi0};
    die "Capture requires a stopped slot\n" if PVE::QemuServer::check_running($id);

    PVE::Storage::activate_volumes($scfg, [$volume]);
    my $path = PVE::Storage::path($scfg, $volume);
    sysopen(my $input, $path, O_RDONLY) or die "Cannot open owned volume\n";
    my $size = sysseek($input, 0, SEEK_END);
    die "Unexpected volume size\n" unless defined $size && $size == $bytes;
    sysseek($input, 0, 0) or die "Cannot rewind owned volume\n";

    # The config lock stays held until gzip has closed the read-only handle.
    my $input_fd = dup2(fileno($input), 0);
    die "Cannot bind owned disk to capture input\n" unless defined($input_fd) && $input_fd == 0;
    my $status = system('/usr/bin/timeout', '--kill-after=5s', $seconds, '/usr/bin/gzip', '-1', '-c');
    close($input);
    eval { PVE::Storage::deactivate_volumes($scfg, [$volume]) };
    $status == 0 or die "Incomplete disk export\n";
});
