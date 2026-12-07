#!/usr/bin/perl
# Lists the volumes of one enrolled dynamic guest from its storage directory.
# The operator pins the guest ID, storage directory and disk size in sudoers.
use strict;
use warnings;
use Cwd qw(abs_path);
use Errno qw(ENOENT);
use JSON::PP qw(encode_json);
use PVE::Storage;

my ($id, $store, $root, $max_bytes) = @ARGV;
die "Invalid inventory scope\n" unless @ARGV == 4 && $id =~ /^[0-9]+$/ &&
    $store =~ /^[A-Za-z0-9-]+$/ && $root =~ m{^/[A-Za-z0-9_/-]+$} && $max_bytes =~ /^[1-9][0-9]+$/;

my $scfg = PVE::Storage::config();
my $spec = PVE::Storage::storage_config($scfg, $store);
die "Storage scope changed\n" unless $spec->{type} eq 'dir' && $spec->{path} eq $root &&
    (abs_path($root) // '') eq $root;

{
    my $dir = "$root/images/$id";
    my @entries;
    if (lstat($dir)) {
        die "Unexpected scope directory\n" unless -d _ && (abs_path($dir) // '') eq $dir;
        opendir(my $scan, $dir) or die "Cannot inspect owned volumes\n";
        for my $name (readdir $scan) {
            next if $name eq '.' || $name eq '..';
            die "Unexpected scope volume\n" unless $name =~ /^vm-\Q$id\E-(?:disk-[0-9]+|cloudinit)\.raw$/ &&
                -f "$dir/$name" && (abs_path("$dir/$name") // '') eq "$dir/$name";
            push @entries, { volid => "$store:$id/$name" };
            die "Unexpected scope volume count\n" if @entries > 8;
        }
        closedir($scan);
    } elsif (!$!{ENOENT}) {
        die "Cannot inspect scoped storage directory\n";
    }
    print encode_json(\@entries), "\n";
}
