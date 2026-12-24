#!/usr/bin/perl
# Host-pool disk helper for the lease allocator, run as a forced SSH command
# through lease-pool-ssh. The operator pins the mode, guest-ID range and
# thin-pool storage in authorized_keys and sudoers; the client supplies only
# the request words, which are validated here.
#
#   inventory capacity
#       Reports writable data bytes and the kernel thin metadata watermark.
#   inventory VMID
#       Lists the volumes VMID owns on the storage, from LVM itself.
#   read-dynamic LEASE UUID GENERATION VOLUME DISK_MIB
#       Streams the stopped guest's whole boot volume as gzip, holding the
#       Proxmox config lock until the stream closes.
#   install-image SHA256 VERSION   (mode "image", pinned TEMPLATE NAME UUID BRIDGE
#                                   and optionally display=serial0|std|virtio)
#       Reads the zstd-compressed lease image on stdin, checks its SHA-256 and
#       rebuilds the pool template in place with the pinned ID, name, hardware
#       UUID, bridge and display, so every pool clones the same versioned image.
#       The display defaults to the serial console; a desktop recipe pins a
#       graphical one.
#   custom-fence-v2 SHA256           (locked digest lookup and one-use install ticket)
#   custom-page FIRST                (bounded inventory for reconciliation)
#   custom-install-v2 SHA256 DISPLAY AVAILABLE_BYTES HELD_BYTES
#       stdin starts with a canonical ticket UUID and LF, then image bytes.
#   custom-remove SHA256             (pinned TEMPLATES=A-B, BRIDGE and CLONE grants)
#   custom-list
#       Manage a custom-image pool's per-digest templates, which live in the
#       pinned template range outside the lease slots. An install reads an
#       owner's zstd-compressed raw image on stdin, checks its SHA-256, refuses
#       one that decompresses beyond the measured physical budget, and builds the template
#       lease-image-<first 12 hex> in the lowest free ID with a new hardware
#       UUID. An existing template with that digest is reused. Each pinned
#       USER[!TOKEN]:ROLE grant, whose role holds exactly VM.Audit and VM.Clone,
#       lets the allocator clone it. Removal refuses while a pool clone is in
#       flight. Templates are never rebuilt in place: one digest, one template.
#   console-grant LEASE VMID          (mode "console", pinned ROLE_PREFIX and
#   console-token LEASE VMID EXPIRE    ISO storage or "-")
#   console-revoke LEASE VMID
#       Manage the Proxmox user leaseconsole-LEASE@pve for one lease's own
#       guest. A grant gives that user exactly the pinned PREFIXConsole role
#       (VM.Console, VM.PowerMgmt, VM.Config.CDROM) on /vms/VMID and, with an
#       ISO storage pinned, PREFIXIsoReader (Datastore.Audit) on that storage.
#       VMID must be in the pinned range and named lease-LEASE. A token request
#       replaces the user's "console" token, without privilege separation and
#       expiring at EXPIRE, and prints its secret. Revocation removes the
#       user's tokens and then the user, which removes its permissions.
use strict;
use warnings;
use Fcntl qw(O_RDONLY SEEK_END O_CREAT O_RDWR O_NOFOLLOW F_SETFD :flock);
use POSIX qw(dup2);
use JSON::PP qw(encode_json);
use Digest::SHA;
use File::Temp qw(tempdir);
use PVE::QemuConfig;
use PVE::QemuServer;
use PVE::Storage;
use PVE::INotify;

my ($mode, $first, $last, $store, @request) = @ARGV;
my ($template, $template_name, $template_uuid, $bridge);
my $display = 'serial0';
my ($role_prefix, $iso_store);
my ($templates_first, $templates_last, @clone_grants);
if (($mode // '') eq 'custom') {
    my ($range, $max, $custom_bridge, $grants) = splice(@request, 0, 4);
    die "Invalid custom image scope\n" unless defined $grants && $range =~ /^([1-9][0-9]{2,8})-([1-9][0-9]{2,8})$/;
    ($templates_first, $templates_last) = ($1, $2);
    die "Invalid custom image scope\n" unless $templates_first <= $templates_last &&
        $max =~ /^(?:physical|[1-9][0-9]*)$/ &&
        $custom_bridge =~ /^vmbr[0-9]{1,4}$/;
    $bridge = $custom_bridge;
    for my $grant (split /,/, $grants) {
        # A privilege-separated token holds only what both it and its user
        # are granted, so a grant names the user, the token or both.
        my ($who, $role) = $grant =~ /^([a-z][a-z0-9._-]{0,63}\@pve(?:![A-Za-z][A-Za-z0-9_-]{0,63})?):([A-Z][A-Za-z0-9]{0,62})$/
            or die "Invalid clone grant\n";
        push @clone_grants, [$who, $role, index($who, '!') >= 0 ? '--tokens' : '--users'];
    }
    die "Invalid clone grant\n" unless @clone_grants && @clone_grants <= 4;
}
if (($mode // '') eq 'console') {
    ($role_prefix, $iso_store) = splice(@request, 0, 2);
}
if (($mode // '') eq 'image') {
    ($template, $template_name, $template_uuid, $bridge) = splice(@request, 0, 4);
    if (@request && $request[0] =~ /^display=(serial0|std|virtio)$/) {
        $display = $1;
        shift @request;
    }
}
die "Invalid pool scope\n" unless defined $store && $mode =~ /^(inventory|read|image|console|custom)$/ &&
    $first =~ /^[1-9][0-9]{2,8}$/ && $last =~ /^[1-9][0-9]{2,8}$/ && $first <= $last &&
    $store =~ /^[A-Za-z0-9-]+$/;

my $scfg = PVE::Storage::config();
my $spec = PVE::Storage::storage_config($scfg, $store);
die "Storage scope changed\n" unless ($spec->{type} eq 'lvmthin' || $spec->{type} eq 'zfspool') && !$spec->{shared};

sub pooled {
    my ($id) = @_;
    return defined $id && $id =~ /^[1-9][0-9]*$/ && $id >= $first && $id <= $last;
}

my $verb = shift(@request) // '';
if ($mode eq 'console') {
    console_request();
    exit 0;
}
if ($mode eq 'custom') {
    # Read just the fixed header before taking the storage lock. Never put
    # the ticket in sudo arguments, diagnostics or a scratch file.
    my $ticket;
    if ($verb eq 'custom-install-v2') {
        die "Invalid custom image request\n" unless @request == 4;
        binmode(STDIN) or die "Cannot open image stream\n";
        my $frame = '';
        while (length($frame) < 37) {
            my $count = sysread(STDIN, $frame, 37 - length($frame), length($frame));
            die "Incomplete image header\n" unless $count;
        }
        ($ticket) = $frame =~ /\A([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\n\z/;
        die "Invalid image header\n" unless defined $ticket;
    }
    # Serialize inventory and mutation on the pinned storage across SSH
    # disconnects. Keep the lock inherited by foreground import processes.
    sysopen(my $lock, "/run/lease-pool-$store.lock", O_CREAT | O_RDWR | O_NOFOLLOW, 0600)
        or die "Cannot open image lock\n";
    flock($lock, LOCK_EX | LOCK_NB) or die "An image operation is still in progress\n";
    fcntl($lock, F_SETFD, 0) or die "Cannot retain image lock\n";
    custom_request($lock, $ticket);
    exit 0;
}
if ($mode eq 'image') {
    my $guid = qr/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/;
    my ($sha, $version) = @request;
    die "Invalid image request\n" unless $verb eq 'install-image' && @request == 2 &&
        defined $template && $template =~ /^[1-9][0-9]{2,8}$/ && !pooled($template) &&
        $template_name =~ /^[a-z][a-z0-9-]{0,62}$/ && $template_uuid =~ /^$guid$/ &&
        $bridge =~ /^vmbr[0-9]{1,4}$/ && $sha =~ /^[a-f0-9]{64}$/ && $version =~ /^[a-z0-9][a-z0-9.-]{0,63}$/;
    my $node = PVE::INotify::nodename();
    # A clone in flight reads the template; leave it alone until clones finish.
    for my $id ($first .. $last) {
        my $path = "/etc/pve/nodes/$node/qemu-server/$id.conf";
        next unless -e $path;
        open(my $conf, '<', $path) or die "Cannot read guest $id\n";
        die "A pool clone is in progress; retry later\n" if grep { /^lock:\s*clone/ } <$conf>;
    }
    my $existing = "/etc/pve/nodes/$node/qemu-server/$template.conf";
    if (-e $existing) {
        my $conf = PVE::QemuConfig->load_config($template);
        die "Template ID holds another guest\n" unless $conf->{template} && ($conf->{name} // '') eq $template_name;
        if (($conf->{description} // '') =~ /(?:^|\s)sha256=\Q$sha\E(?:\s|$)/) {
            print encode_json({ installed => $version, changed => JSON::PP::false }), "\n";
            exit 0;
        }
    }
    my $work = tempdir('lease-image-XXXXXX', DIR => '/var/tmp', CLEANUP => 1);
    open(my $out, '>', "$work/image.raw.zst") or die "Cannot stage the image\n";
    binmode(STDIN); binmode($out);
    my $digest = Digest::SHA->new(256);
    while (read(STDIN, my $chunk, 1 << 20)) { $digest->add($chunk); print {$out} $chunk or die "Cannot stage the image\n"; }
    close($out) or die "Cannot stage the image\n";
    die "Image SHA-256 mismatch\n" unless $digest->hexdigest eq $sha;
    system('/usr/bin/zstd', '-q', '-d', '--sparse', "$work/image.raw.zst", '-o', "$work/image.raw") == 0 or die "Cannot decompress the image\n";
    my $run = sub { system(@_) == 0 or die "Template rebuild failed: $_[0] $_[1]\n" };
    # Destroying a guest drops its ACL entries, including the allocator's clone
    # grant; record them and restore them on the rebuilt template.
    my @grants;
    if (-e $existing) {
        my $acl = `pvesh get /access/acl --output-format json`;
        die "Cannot read template permissions\n" if $?;
        for my $entry (@{ JSON::PP::decode_json($acl) }) {
            next unless ($entry->{path} // '') eq "/vms/$template";
            my $kind = { user => '--users', token => '--tokens', group => '--groups' }->{$entry->{type}} or next;
            push @grants, [$kind, $entry->{ugid}, $entry->{roleid}, $entry->{propagate} ? 1 : 0];
        }
    }
    my $restore = sub {
        system('pveum', 'acl', 'modify', "/vms/$template", $_->[0], $_->[1], '--roles', $_->[2],
            '--propagate', $_->[3]) == 0 or die "Cannot restore template permission $_->[1]\n" for @grants;
    };
    my $rebuilt = eval {
        $run->('qm', 'destroy', $template, '--purge', '1') if -e $existing;
        # A volume the destroyed template left behind (one still held open,
        # for example) would shift the imported volume's pinned name.
        # pvesm free reports success even when ZFS refuses a busy volume, so
        # the listing is checked again afterwards.
        my $volumes = sub {
            my $listing = `pvesh get /nodes/$node/storage/$store/content --vmid $template --output-format json`;
            die "Cannot list the template's volumes\n" if $?;
            return map { $_->{volid} } @{ JSON::PP::decode_json($listing) };
        };
        system('pvesm', 'free', $_) for $volumes->();
        my @left = $volumes->();
        die "Volume @left of the old template is still in use; release it and retry\n" if @left;
        $run->('qm', 'create', $template, '--name', $template_name, '--memory', '512', '--cores', '1',
            '--cpu', 'host', '--agent', 'enabled=1', '--ostype', 'l26', '--scsihw', 'virtio-scsi-pci',
            '--net0', "virtio,bridge=$bridge", '--ipconfig0', 'ip=dhcp', '--serial0', 'socket',
            '--vga', $display, '--smbios1', "uuid=$template_uuid",
            '--description', "lease-image $version sha256=$sha");
        $run->('qm', 'disk', 'import', $template, "$work/image.raw", $store, '--format', 'raw');
        my $imported = PVE::QemuConfig->load_config($template)->{unused0} // '';
        die "The image was imported as $imported instead of the pinned volume\n"
            unless $imported eq "$store:vm-$template-disk-0";
        $run->('qm', 'set', $template, '--scsi0', "$imported,discard=on,ssd=1",
            '--boot', 'order=scsi0', '--ide2', "$store:cloudinit");
        $run->('qm', 'template', $template);
        1;
    };
    my $error = $@;
    # Proxmox drops a guest's permissions when it is destroyed; put them back
    # even when the rebuild failed, so a retry and the pool keep their grants.
    $restore->();
    die $error unless $rebuilt;
    print encode_json({ installed => $version, changed => JSON::PP::true }), "\n";
    exit 0;
}
# No caller-selected device or command. Only the storage pinned by sudoers.
sub read_line {
    open(my $fh, '-|', @_) or die "Cannot read host capacity\n";
    my @lines = <$fh>;
    close($fh) && @lines == 1 or die "Invalid capacity report\n";
    chomp($lines[0]);
    return $lines[0];
}

sub pool_capacity {
    my $node = PVE::INotify::nodename();
    my $report = { node => $node, storage => $store, type => $spec->{type} };
    if ($spec->{type} eq 'zfspool') {
        my $pool = $spec->{pool};
        die "Invalid dataset\n" unless $pool =~ /^[a-zA-Z0-9][a-zA-Z0-9_.\/-]*$/;
        my $free = read_line('/usr/sbin/zfs', 'get', '-Hp', '-o', 'value', 'available', $pool);
        die "Invalid dataset capacity\n" unless $free =~ /^\d+$/;
        my $used = read_line('/usr/sbin/zfs', 'get', '-Hp', '-o', 'value', 'used', $pool);
        die "Invalid dataset usage\n" unless $used =~ /^\d+$/;
        return { %$report, available => 0 + $free, total => $free + $used };
    }
    my @names = @$spec{qw(vgname thinpool)};
    for (@names) {
        die "Invalid thin pool\n" unless defined && /^[a-zA-Z0-9_.+][a-zA-Z0-9_.+-]*$/;
        s/-/--/g;
    }
    my $device = join('-', @names, 'tpool');
    my $table = read_line('/usr/sbin/dmsetup', 'table', $device);
    my ($sectors) = $table =~ /^0 \d+ thin-pool \d+:\d+ \d+:\d+ ([1-9]\d*) /;
    my $status = read_line('/usr/sbin/dmsetup', 'status', $device);
    # Kernel dm-thin status reports a metadata low watermark in blocks.
    # Reject failed, read-only, out-of-data-space and needs_check states.
    my ($mu,$mt,$du,$dt,$low) = $status =~
        /^0 \d+ thin-pool \d+ (\d+)\/(\d+) (\d+)\/(\d+) (?:-|\d+) rw (?:no_)?discard_passdown (?:queue|error)_if_no_space - (\d+)\s*$/;
    die "Thin pool status unverified\n" unless defined($low) && $sectors && $mt && $dt &&
        $mu <= $mt && $du <= $dt && $low < $mt;
    die "Thin metadata at kernel watermark\n" if $mt - $mu <= $low;
    return { %$report, available => ($dt - $du) * $sectors * 512,
        total => $dt * $sectors * 512, metadata_free => $mt - $mu, metadata_low => 0 + $low };
}

if ($mode eq 'inventory' && $verb eq 'inventory' && @request == 1 && $request[0] eq 'capacity') {
    print encode_json(pool_capacity()), "\n";
    exit 0;
}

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

sub pve_json {
    # A list open runs the command without a shell, so no argument is split.
    open(my $output, '-|', @_, '--output-format', 'json') or die "Cannot read Proxmox access control\n";
    my $text = do { local $/; <$output> };
    close($output) or die "Cannot read Proxmox access control\n";
    return JSON::PP::decode_json($text);
}

sub console_request {
    die "Invalid console scope\n" unless defined $role_prefix && $role_prefix =~ /^[A-Z][A-Za-z0-9]{0,30}$/ &&
        defined $iso_store && ($iso_store eq '-' || $iso_store =~ /^[A-Za-z0-9-]+$/);
    my ($lease, $id, $expire) = @request;
    my $arity = { 'console-grant' => 2, 'console-token' => 3, 'console-revoke' => 2 }->{$verb};
    die "Invalid console request\n" unless $arity && @request == $arity && $lease =~ /^[a-f0-9]{32}$/ && pooled($id);
    my $user = "leaseconsole-$lease\@pve";
    my $comment = "lease console vmid=$id";
    my $console_role = "${role_prefix}Console";
    my $iso_role = "${role_prefix}IsoReader";
    my $users = { map { $_->{userid} => $_ } @{ pve_json('pveum', 'user', 'list') } };
    my $grants = sub {
        return [ sort map { "$_->{path} $_->{roleid}" }
            grep { $_->{type} eq 'user' && $_->{ugid} eq $user } @{ pve_json('pveum', 'acl', 'list') } ];
    };
    my @expected = sort ("/vms/$id $console_role", $iso_store eq '-' ? () : ("/storage/$iso_store $iso_role"));
    if (my $existing = $users->{$user}) {
        # A user whose comment names another guest belongs to another scope.
        die "Console user belongs to another guest\n" unless ($existing->{comment} // '') eq $comment;
    }
    if ($verb eq 'console-revoke') {
        if ($users->{$user}) {
            # Deleting a user leaves its token secrets behind, so remove the
            # tokens first.
            for my $token (@{ pve_json('pveum', 'user', 'token', 'list', $user) }) {
                system('pveum', 'user', 'token', 'remove', $user, $token->{tokenid}) == 0
                    or die "Cannot remove a console token\n";
            }
            system('pveum', 'user', 'delete', $user) == 0 or die "Cannot delete the console user\n";
        }
        die "Console permissions remain\n" if @{ $grants->() };
        open(my $secrets, '<', '/etc/pve/priv/token.cfg') or die "Cannot read token secrets\n";
        die "A console token secret remains\n" if grep { index($_, "$user!") == 0 } <$secrets>;
        print encode_json({ revoked => JSON::PP::true }), "\n";
        return;
    }
    my $node = PVE::INotify::nodename();
    die "Guest $id is not this lease's guest\n" unless -e "/etc/pve/nodes/$node/qemu-server/$id.conf";
    my $conf = PVE::QemuConfig->load_config($id);
    die "Guest $id is not this lease's guest\n" if $conf->{template} || ($conf->{name} // '') ne "lease-$lease";
    my $roles = { map { $_->{roleid} => join(',', sort split /,/, $_->{privs} // '') } @{ pve_json('pveum', 'role', 'list') } };
    die "Role $console_role must hold exactly VM.Config.CDROM, VM.Console and VM.PowerMgmt\n"
        unless ($roles->{$console_role} // '') eq 'VM.Config.CDROM,VM.Console,VM.PowerMgmt';
    if ($iso_store ne '-') {
        die "Role $iso_role must hold exactly Datastore.Audit\n" unless ($roles->{$iso_role} // '') eq 'Datastore.Audit';
        my $iso_spec = PVE::Storage::storage_config($scfg, $iso_store);
        die "Storage $iso_store must hold only ISO images\n" unless ($iso_spec->{content} && join(',', sort keys %{ $iso_spec->{content} }) eq 'iso');
    }
    if ($verb eq 'console-grant') {
        if (!$users->{$user}) {
            system('pveum', 'user', 'add', $user, '--comment', $comment) == 0 or die "Cannot create the console user\n";
        }
        system('pveum', 'acl', 'modify', "/vms/$id", '--users', $user, '--roles', $console_role, '--propagate', '0') == 0
            or die "Cannot grant the guest console\n";
        if ($iso_store ne '-') {
            system('pveum', 'acl', 'modify', "/storage/$iso_store", '--users', $user, '--roles', $iso_role, '--propagate', '0') == 0
                or die "Cannot grant the ISO storage\n";
        }
        die "Console permissions differ from the grant\n" unless join("\n", @{ $grants->() }) eq join("\n", @expected);
        print encode_json({ granted => JSON::PP::true }), "\n";
        return;
    }
    my $now = time();
    die "Invalid console token expiry\n" unless $expire =~ /^[1-9][0-9]{9}$/ && $expire > $now && $expire < $now + 400 * 86400;
    die "The console is not granted\n" unless $users->{$user} && join("\n", @{ $grants->() }) eq join("\n", @expected);
    my $tokens = pve_json('pveum', 'user', 'token', 'list', $user);
    if (grep { $_->{tokenid} eq 'console' } @$tokens) {
        system('pveum', 'user', 'token', 'remove', $user, 'console') == 0 or die "Cannot replace the console token\n";
    }
    my $token = pve_json('pveum', 'user', 'token', 'add', $user, 'console', '--privsep', '0',
        '--expire', $expire, '--comment', "lease $lease");
    die "Unexpected console token\n" unless ($token->{'full-tokenid'} // '') eq "$user!console" && ($token->{value} // '') =~ /^[a-f0-9-]{36}$/;
    print encode_json({ token_id => $token->{'full-tokenid'}, secret => $token->{value} }), "\n";
}

sub custom_request {
    # Proxmox commands report progress on standard output; only this
    # helper's JSON reply may reach the allocator there.
    open(my $reply, '>&', \*STDOUT) or die "Cannot keep the reply channel\n";
    open(STDOUT, '>', '/dev/null') or die "Cannot quiet Proxmox commands\n";
    select($reply);
    $| = 1;
    my $node = PVE::INotify::nodename();
    die "The template range overlaps the lease slots\n" if $templates_first <= $last && $templates_last >= $first;
    my $conf_path = sub {
        my ($id) = @_;
        for my $path (glob("/etc/pve/nodes/*/qemu-server/$id.conf"), glob("/etc/pve/nodes/*/lxc/$id.conf")) {
            return $path if -e $path;
        }
        return undef;
    };
    my $local = sub { -e "/etc/pve/nodes/$node/qemu-server/$_[0].conf" };
    my $page = $verb eq 'custom-page';
    my $all = $verb eq 'custom-list' || $page;
    my $start = $templates_first;
    if ($page) {
        die "Invalid image cursor\n" unless @request == 1 && $request[0] =~ /^[1-9][0-9]{2,8}$/
            && $request[0] >= $templates_first && $request[0] <= $templates_last;
        $start = $request[0];
    } elsif (!$all) {
        die "Invalid image digest\n" unless @request && $request[0] =~ /^[a-f0-9]{64}$/;
    }
    # A completed template must be clonable by every enrolled principal.
    # qm template can succeed before either of the ACL writes completes.
    my ($roles, $acls);
    my $verify_roles = sub {
        $roles //= { map { $_->{roleid} => join(',', sort split /,/, $_->{privs} // '') }
            @{ pve_json('pveum', 'role', 'list') } };
        for my $grant (@clone_grants) {
            die "Unexpected image role\n" unless ($roles->{$grant->[1]} // '') eq 'VM.Audit,VM.Clone';
        }
    };
    my $describe = sub {
        my ($id) = @_;
        return undef unless $local->($id);
        my $conf = PVE::QemuConfig->load_config($id);
        my ($sha) = ($conf->{description} // '') =~ /^lease-image custom sha256=([a-f0-9]{64})\s*$/;
        return undef unless $sha && ($all || $sha eq $request[0]);
        my ($uuid) = ($conf->{smbios1} // '') =~ /(?:^|,)uuid=([a-f0-9-]{36})(?:,|$)/;
        my ($size) = ($conf->{scsi0} // '') =~ /(?:^|,)size=([1-9][0-9]*)G(?:,|$)/;
        my $volume = "$store:base-$id-disk-0";
        die "Unsettled image template requires reconciliation\n" unless $uuid && $size &&
            $conf->{template} && !$conf->{lock} && !keys %{$conf->{pending} // {}} &&
            ($conf->{name} // '') eq 'lease-image-' . substr($sha, 0, 12) &&
            ($conf->{boot} // '') eq 'order=scsi0' &&
            (split /,/, $conf->{scsi0})[0] eq $volume;
        my $disks = PVE::Storage::vdisk_list($scfg, $store, $id);
        die "Missing template volume\n" unless grep { $_->{volid} eq $volume } @{$disks->{$store} // []};
        $verify_roles->();
        $acls //= pve_json('pveum', 'acl', 'list');
        for my $grant (@clone_grants) {
            my $type = $grant->[2] eq '--users' ? 'user' : 'token';
            die "Incomplete image clone grants\n" unless grep {
                $_->{path} eq "/vms/$id" && $_->{type} eq $type && $_->{ugid} eq $grant->[0] &&
                $_->{roleid} eq $grant->[1] && defined($_->{propagate}) && !$_->{propagate}
            } @$acls;
        }
        return { template_id => "$id", template_name => $conf->{name}, template_uuid => $uuid,
                 sha256 => $sha, disk_mib => $size * 1024 };
    };
    my @held;
    opendir(my $dir, "/etc/pve/nodes/$node/qemu-server") or die "Cannot inspect templates\n";
    my @ids = sort { $a <=> $b } grep { $_ >= $start && $_ <= $templates_last }
        map { m{^([1-9][0-9]{2,8})\.conf$} ? $1 : () } readdir($dir);
    closedir($dir) or die "Cannot close template inventory\n";
    for my $id (@ids) {
        my $template = $describe->($id) or next;
        if ($page && length(encode_json({ templates => [@held, $template], next => $templates_last })) + 1 > 64 * 1024) {
            die "Template exceeds helper frame\n" unless @held;
            print encode_json({ templates => \@held, next => 0 + $id }), "\n";
            return;
        }
        die "Duplicate image digest requires reconciliation\n" if !$all && @held;
        push @held, $template;
    }
    if ($page) {
        print encode_json({ templates => \@held, next => 0 }), "\n";
        return;
    }
    my $clone_in_flight = sub {
        for my $id ($first .. $last) {
            my $path = "/etc/pve/nodes/$node/qemu-server/$id.conf";
            next unless -e $path;
            open(my $conf, '<', $path) or die "Cannot read guest $id\n";
            return 1 if grep { /^lock:\s*clone/ } <$conf>;
        }
        return 0;
    };
    if ($verb eq 'custom-list') {
        die "Invalid custom image request\n" if @request;
        print encode_json(\@held), "\n";
        return;
    }
    # Each fenced listing invalidates any install still delayed in SSH.
    # The lock is shared across this storage. Bind its ticket to the exact
    # enrolled range and consume it before reading any image bytes.
    my ($lock, $ticket) = @_;
    my $scope = "v2:$first-$last:$templates_first-$templates_last";
    if ($verb eq 'custom-fence-v2') {
        die "Invalid custom image request\n" unless @request == 1;
        $ticket = read_line('/usr/bin/cat', '/proc/sys/kernel/random/uuid');
        die "Cannot create ticket\n" unless $ticket =~ /^[a-f0-9-]{36}$/;
        my $record = "$scope:$request[0]:$ticket";
        truncate($lock, 0) && syswrite($lock, $record) == length($record)
            or die "Cannot record ticket\n";
        print encode_json({ templates => \@held, ticket => $ticket }), "\n";
        return;
    }
    my ($sha, $display, $budget, $held_bytes) = @request;
    die "Invalid custom image request\n" unless defined $sha && $sha =~ /^[a-f0-9]{64}$/;
    my ($existing) = grep { $_->{sha256} eq $sha } @held;
    if ($verb eq 'custom-remove') {
        die "Invalid custom image request\n" unless @request == 1;
        if ($existing) {
            die "A pool clone is in progress; retry later\n" if $clone_in_flight->();
            system('qm', 'destroy', $existing->{template_id}, '--purge', '1') == 0
                or die "Cannot remove the image template\n";
            my $left = PVE::Storage::vdisk_list($scfg, $store, $existing->{template_id});
            die "Volumes of the removed template remain\n" if @{ $left->{$store} // [] };
        }
        print encode_json({ removed => JSON::PP::true }), "\n";
        return;
    }
    die "Invalid custom image request\n" unless $verb eq 'custom-install-v2' && @request == 4 && defined $ticket && $held_bytes =~ /^[0-9]+$/ && $budget =~ /^[1-9][0-9]*$/ &&
        $display =~ /^(serial0|std|virtio)$/;
    my $record = <$lock> // '';
    die "Stale image install ticket\n" unless $record eq "$scope:$sha:$ticket" && truncate($lock, 0);
    $verify_roles->();
    my $template_name = 'lease-image-' . substr($sha, 0, 12);
    if ($existing) {
        print encode_json({ %$existing, changed => JSON::PP::false }), "\n";
        return;
    }
    # The lowest ID that no guest anywhere in the cluster holds and no volume
    # on the pool storage still names.
    my $id;
    for my $candidate ($templates_first .. $templates_last) {
        next if $conf_path->($candidate) || @{ PVE::Storage::vdisk_list($scfg, $store, $candidate)->{$store} // [] };
        $id = $candidate;
        last;
    }
    die "Every image template ID is in use; retire an image first\n" unless defined $id;
    # Use the unprivileged space on the actual staging filesystem.
    my $scratch = sub {
        my $stat = read_line('/usr/bin/stat', '-f', '-c', '%a %S', '/var/tmp');
        my ($blocks, $unit) = $stat =~ /^(\d+) ([1-9]\d*)$/;
        die "Cannot verify image scratch space\n" unless defined $blocks;
        return $blocks * $unit;
    };
    my $limit = $scratch->();
    my $work = tempdir('lease-image-XXXXXX', DIR => '/var/tmp', CLEANUP => 1);
    open(my $out, '>', "$work/image.raw.zst") or die "Cannot stage the image\n";
    binmode($out);
    my $digest = Digest::SHA->new(256);
    my $read = 0;
    while (1) {
        my $count = sysread(STDIN, my $chunk, 1 << 20);
        die "Cannot read image stream\n" unless defined $count;
        last unless $count;
        $read += $count;
        die "The compressed image exceeds available scratch space\n" if $read > $limit;
        $digest->add($chunk);
        print {$out} $chunk or die "Cannot stage the image\n";
    }
    close($out) or die "Cannot stage the image\n";
    die "Image SHA-256 mismatch\n" unless $digest->hexdigest eq $sha;
    # Keep a hard decompression bound. Recheck the scratch filesystem after
    # staging the compressed input and cap at actual pool data and budget.
    $limit = $scratch->();
    my $available = pool_capacity()->{available} - $held_bytes;
    $limit = $available if $available < $limit;
    $limit = $budget if $budget < $limit;
    die "No room to decompress the image\n" unless $limit > 0;
    system('/usr/bin/prlimit', "--fsize=$limit", '--', '/usr/bin/zstd', '-q', '-d', '--sparse',
        "$work/image.raw.zst", '-o', "$work/image.raw") == 0
        or die "The image does not decompress within $limit bytes\n";
    unlink("$work/image.raw.zst");
    my $bytes = -s "$work/image.raw";
    die "The image is empty\n" unless $bytes;
    my $gib = int(($bytes + 1073741823) / 1073741824);
    die "Insufficient physical space for the template\n"
        if $gib * 1073741824 > $budget || $gib * 1073741824 > pool_capacity()->{available} - $held_bytes;
    open(my $random, '<', '/proc/sys/kernel/random/uuid') or die "Cannot create a hardware UUID\n";
    chomp(my $uuid = <$random>);
    my $run = sub { system(@_) == 0 or die "Template build failed: $_[0] $_[1]\n" };
    my $built = eval {
        $run->('qm', 'create', $id, '--name', $template_name, '--memory', '512', '--cores', '1',
            '--cpu', 'host', '--agent', 'enabled=1', '--ostype', 'l26', '--scsihw', 'virtio-scsi-pci',
            '--net0', "virtio,bridge=$bridge", '--ipconfig0', 'ip=dhcp', '--serial0', 'socket',
            '--vga', $display, '--smbios1', "uuid=$uuid",
            '--description', "lease-image custom sha256=$sha");
        $run->('qm', 'disk', 'import', $id, "$work/image.raw", $store, '--format', 'raw');
        my $imported = PVE::QemuConfig->load_config($id)->{unused0} // '';
        die "The image was imported as $imported instead of the expected volume\n"
            unless $imported eq "$store:vm-$id-disk-0";
        $run->('qm', 'set', $id, '--scsi0', "$imported,discard=on,ssd=1",
            '--boot', 'order=scsi0', '--ide2', "$store:cloudinit");
        $run->('qm', 'disk', 'resize', $id, 'scsi0', "${gib}G") if $bytes != $gib * 1073741824;
        $run->('qm', 'template', $id);
        for my $grant (@clone_grants) {
            $run->('pveum', 'acl', 'modify', "/vms/$id", $grant->[2], $grant->[0], '--roles', $grant->[1], '--propagate', '0');
        }
        1;
    };
    if (!$built) {
        my $error = $@;
        # A competing creator can win the ID after inventory. Never remove
        # a guest on the strength of an ID alone.
        if ($local->($id)) {
            my $conf = PVE::QemuConfig->load_config($id);
            system('qm', 'destroy', $id, '--purge', '1')
                if ($conf->{name} // '') eq $template_name &&
                   ($conf->{description} // '') =~ /^lease-image custom sha256=\Q$sha\E\s*$/ &&
                   ($conf->{smbios1} // '') =~ /(?:^|,)uuid=\Q$uuid\E(?:,|$)/;
        }
        die $error;
    }
    undef $acls;
    my $template = $describe->($id) or die "The built template does not describe itself\n";
    print encode_json({ %$template, changed => JSON::PP::true }), "\n";
}
