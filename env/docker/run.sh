#!/bin/bash
# In-container entry. usage: run.sh <check|test|shell>
# Env: PG_TESTCMD / PG_CHECKCMD (built by host), PG_UID/PG_GID (chown /out), PG_WORKDIR (image ENV)
phase=${1:-test}
mkdir -p /out
sync_worktree() {
  [ -d /mnt/wt ] || return 0
  cd /src
  if command -v perl >/dev/null 2>&1; then
    perl -e '
      use strict; use warnings; use File::Path qw(make_path); use File::Basename qw(dirname);
      if (open my $mf, "<", "/opt/pg/manifest.txt") {
        while (my $f = <$mf>) {
          chomp $f; next if $f eq "";
          unlink "/src/$f" unless -e "/mnt/wt/$f" || -l "/mnt/wt/$f";
        }
        close $mf;
      }
      sub same_file {
        my ($a, $b) = @_;
        return 0 if -l $b || !-f $b;
        my @sa = stat($a); my @sb = stat($b);
        return 0 unless @sa && @sb && $sa[7] == $sb[7];
        open my $fa, "<:raw", $a or return 0;
        open my $fb, "<:raw", $b or return 0;
        my ($ba, $bb, $eq) = ("", "", 1);
        while (1) {
          my $ra = read($fa, $ba, 65536);
          my $rb = read($fb, $bb, 65536);
          if (!defined $ra || !defined $rb || $ra != $rb || $ba ne $bb) { $eq = 0; last; }
          last if $ra == 0;
        }
        close $fa; close $fb;
        return $eq;
      }
      sub copy_file {
        my ($a, $b) = @_;
        make_path(dirname($b));
        unlink $b if -l $b;
        open my $fa, "<:raw", $a or die "open $a: $!";
        open my $fb, ">:raw", $b or die "open $b: $!";
        my $buf;
        while (my $n = read($fa, $buf, 65536)) { print $fb $buf; }
        close $fa; close $fb;
        my @st = stat($a); chmod($st[2] & 07777, $b) if @st;
      }
      my @q = ("");
      while (@q) {
        my $rel = shift @q;
        my $dir = $rel eq "" ? "/mnt/wt" : "/mnt/wt/$rel";
        opendir my $dh, $dir or next;
        for my $e (readdir $dh) {
          next if $e eq "." || $e eq "..";
          my $r = $rel eq "" ? $e : "$rel/$e";
          next if $e eq "node_modules" || $r eq ".git" || $r eq "target" || $r eq ".venv";
          my $s = "/mnt/wt/$r"; my $d = "/src/$r";
          if (-l $s) {
            my $t = readlink($s);
            next if -l $d && defined(readlink($d)) && readlink($d) eq $t;
            make_path(dirname($d)); unlink $d if -e $d || -l $d; symlink($t, $d);
          } elsif (-d $s) {
            push @q, $r;
          } elsif (-f $s) {
            copy_file($s, $d) unless same_file($s, $d);
          }
        }
        closedir $dh;
      }
    ' && return 0
  fi
  while IFS= read -r f; do [ -e "/mnt/wt/$f" ] || [ -L "/mnt/wt/$f" ] || rm -f "/src/$f"; done < /opt/pg/manifest.txt
  (cd /mnt/wt && find . \( -type f -o -type l \) -not -path './.git/*' -not -path '*/node_modules/*' -not -path './target/*' -not -path './.venv/*' -printf '%P\n') |
  while IFS= read -r f; do
    if [ -L "/mnt/wt/$f" ]; then mkdir -p "/src/$(dirname "$f")"; cp -P "/mnt/wt/$f" "/src/$f"
    elif ! cmp -s "/mnt/wt/$f" "/src/$f"; then mkdir -p "/src/$(dirname "$f")"; cp "/mnt/wt/$f" "/src/$f"; fi
  done
}
sync_worktree
cd "$PG_WORKDIR" || exit 99
rc=0
case "$phase" in
  check) eval "$PG_CHECKCMD"; rc=$? ;;
  test)  eval "$PG_TESTCMD" > /out/test.log 2>&1; rc=$?; echo $rc > /out/test.rc ;;
  shell) exec bash ;;
esac
[ -n "$PG_UID" ] && chown -R "$PG_UID:${PG_GID:-$PG_UID}" /out 2>/dev/null
exit $rc
