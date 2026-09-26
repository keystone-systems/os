# shellcheck shell=bash
# writeShellApplication enables errexit before this body. Collection is
# best-effort and MUST always return success to systemd-sleep.
set +e
set -u
set -o pipefail

snapshot_timeout="${KEYSTONE_POWER_EVENT_TIMEOUT_SECONDS:-5}"
[ "${1:-}" = boot ] && snapshot_timeout="${KEYSTONE_POWER_EVENT_BOOT_TIMEOUT_SECONDS:-25}"
case "$snapshot_timeout" in
  "" | *[!0-9]*) snapshot_timeout=5 ;;
esac

# systemd waits for every system-sleep hook. Run the collector as a bounded
# worker so many individually slow kernel files cannot accumulate into a
# minutes-long delay. The parent always reports success and leaves any partial
# evidence in place.
if [ "${KEYSTONE_POWER_EVENT_WORKER:-false}" != true ]; then
  timeout --kill-after=1s "${snapshot_timeout}s" \
    env KEYSTONE_POWER_EVENT_WORKER=true "$0" "$@" || true
  exit 0
fi

state_root="${KEYSTONE_POWER_EVENT_ROOT:-/var/lib/keystone/power-events}"
run_root="${KEYSTONE_POWER_EVENT_RUN_ROOT:-/run/keystone/power-event-debug}"
sys_root="${KEYSTONE_POWER_EVENT_SYS_ROOT:-/sys}"
proc_root="${KEYSTONE_POWER_EVENT_PROC_ROOT:-/proc}"
debug_root="${KEYSTONE_POWER_EVENT_DEBUG_ROOT:-${sys_root}/kernel/debug}"
busctl_command="${KEYSTONE_POWER_EVENT_BUSCTL:-busctl}"
journalctl_command="${KEYSTONE_POWER_EVENT_JOURNALCTL:-journalctl}"
framework_command="${KEYSTONE_POWER_EVENT_FRAMEWORK_TOOL:-framework_tool}"
pstore_root="${KEYSTONE_POWER_EVENT_PSTORE_ROOT:-${sys_root}/fs/pstore}"
pstore_archive="${KEYSTONE_POWER_EVENT_PSTORE_ARCHIVE:-/var/lib/systemd/pstore}"
max_events="${KEYSTONE_POWER_EVENT_MAX_EVENTS:-40}"
max_kib="${KEYSTONE_POWER_EVENT_MAX_KIB:-65536}"
max_age_days="${KEYSTONE_POWER_EVENT_MAX_AGE_DAYS:-30}"
case "$max_events" in "" | *[!0-9]*) max_events=40 ;; esac
case "$max_kib" in "" | *[!0-9]*) max_kib=65536 ;; esac
case "$max_age_days" in "" | *[!0-9]*) max_age_days=30 ;; esac
umask 077
boot_id="$(head -n 1 "$proc_root/sys/kernel/random/boot_id" 2>/dev/null || true)"

# Cap every source even if a pseudo-file or tool produces unlimited output.
record_command() {
  local destination="$1"
  shift
  if ! timeout --kill-after=1s 1s "$@" 2>&1 | head -c 65536 > "$destination"; then
    printf 'ERROR: read failed or timed out\n' >> "$destination"
    return 1
  fi
  return 0
}

record_framework_ec() {
  local destination="$1" vendor
  mkdir -p "$destination"
  vendor="$(head -c 128 "$sys_root/class/dmi/id/sys_vendor" 2>/dev/null || true)"
  case "$vendor" in
    *Framework*) ;;
    *) printf 'UNAVAILABLE: not Framework DMI\n' > "$destination/status.txt"; return ;;
  esac
  if [ ! -e "$KEYSTONE_POWER_EVENT_EC_DEVICE" ]; then
    printf 'UNAVAILABLE: cros_ec device\n' > "$destination/status.txt"
    return
  fi
  if ! command -v "$framework_command" >/dev/null 2>&1; then
    printf 'UNAVAILABLE: framework_tool\n' > "$destination/status.txt"
    return
  fi
  record_command "$destination/console.txt" "$framework_command" --driver cros-ec --console recent
  record_command "$destination/uptime.txt" "$framework_command" --driver cros-ec --uptimeinfo
  record_command "$destination/version.txt" "$framework_command" --driver cros-ec --versions
}

# Read the previous on-disk format too, so deploying this upgrade preserves
# and classifies existing incident evidence without rewriting it.
event_returned() {
  [ -e "$1/completed" ] || head -c 65536 "$1/metadata.txt" 2>/dev/null | grep -q '^phase=post$'
}

event_value() {
  local directory="$1" file="$2" key="$3"
  if [ -r "$directory/$file" ]; then
    head -n 1 "$directory/$file"
  else
    head -c 65536 "$directory/metadata.txt" 2>/dev/null | grep -m 1 "^$key=" | cut -d= -f2-
  fi
}

retention() {
  local protected="" directory size age total=0 count=0
  local -a eligible=()
  [ -d "$state_root" ] || return
  # Preserve the newest unfinished event for investigation, including an event
  # whose follow-up collection has not yet succeeded.
  for directory in "$state_root"/*; do
    [ -d "$directory" ] || continue
    event_returned "$directory" && continue
    if [ -e "$directory/incomplete.txt" ]; then
      protected="$directory"
    elif [ -z "$protected" ]; then
      protected="$directory"
    fi
  done
  for directory in "$state_root"/*; do
    [ -d "$directory" ] || continue
    [ "$directory" = "$protected" ] && continue
    size="$(du -sk "$directory" 2>/dev/null | cut -f1)"
    size="${size:-0}"
    age="$(find "$directory" -maxdepth 0 -mmin "+$((max_age_days * 1440))" -print 2>/dev/null)"
    if [ -n "$age" ]; then
      rm -rf -- "$directory"
    else
      eligible+=("$directory")
      count=$((count + 1))
      total=$((total + size))
    fi
  done
  for directory in "${eligible[@]}"; do
    [ "$count" -gt "$max_events" ] || [ "$total" -gt "$max_kib" ] || break
    size="$(du -sk "$directory" 2>/dev/null | cut -f1)"
    size="${size:-0}"
    rm -rf -- "$directory"
    count=$((count - 1))
    total=$((total - size))
  done
}

collect_previous_boot() {
  local directory previous_boot source origin destination copied pstore_ok
  local -a events=() journal_status=()
  mkdir -p "$state_root" || return
  # Recover the most recent incident first if a source exhausts our budget.
  mapfile -t events < <(find "$state_root" -mindepth 1 -maxdepth 1 -type d | sort -r)
  for directory in "${events[@]}"; do
    event_returned "$directory" && continue
    [ -e "$directory/previous-boot-collected" ] && continue
    previous_boot="$(event_value "$directory" boot-id boot_id)"
    [ -n "$previous_boot" ] && [ -n "$boot_id" ] || continue
    [ "$previous_boot" != "$boot_id" ] || continue
    case "$previous_boot" in *[!a-zA-Z0-9-]*) continue ;; esac
    printf 'INCOMPLETE: no recorded return before a new boot; cause unknown\n' > "$directory/incomplete.txt"
    # Pstore may already have been archived during early boot. Keep sources
    # separate and collect even when the old journal has been vacuumed.
    # These are recovery-time records; they may predate the selected incident.
    if [ ! -e "$directory/pstore-collected" ]; then
      if [ ! -e "$directory/pstore-provenance.txt" ]; then
        printf 'collection_started_at=%s\ncollection_started_boot=%s\n' "$(date --utc --iso-8601=seconds)" "$boot_id" > "$directory/pstore-provenance.txt"
      fi
      pstore_ok=true
      for origin in live archive; do
        source="$pstore_root"
        [ "$origin" != archive ] || source="$pstore_archive"
        destination="$directory/previous-boot-pstore/$origin"
        mkdir -p "$destination"
        copied=0
        while IFS= read -r source; do
          [ "$copied" -lt 16 ] || break
          # Do not overwrite a successful earlier partial recovery.
          if [ ! -e "$destination/$(basename "$source")" ]; then
            if record_command "$destination/$(basename "$source").partial" head -c 65536 "$source"; then
              mv "$destination/$(basename "$source").partial" "$destination/$(basename "$source")" || pstore_ok=false
            else
              pstore_ok=false
            fi
          fi
          copied=$((copied + 1))
        done < <(find "$source" -maxdepth 2 -type f 2>/dev/null | sort)
      done
      [ "$pstore_ok" != true ] || touch "$directory/pstore-collected"
    fi
    if [ ! -e "$directory/journal-collected" ]; then
      timeout --kill-after=1s 8s "$journalctl_command" --boot "$previous_boot" --no-pager --output=short-iso --lines=2000 2> "$directory/previous-boot-journal-error.txt" \
        | head -c 2097152 > "$directory/previous-boot-journal.partial"
      journal_status=("${PIPESTATUS[@]}")
      if { [ "${journal_status[0]}" -eq 0 ] || [ "${journal_status[0]}" -eq 141 ]; } && [ "${journal_status[1]}" -eq 0 ]; then
        mv "$directory/previous-boot-journal.partial" "$directory/previous-boot-journal.txt" && touch "$directory/journal-collected"
      elif [ -s "$directory/previous-boot-journal.partial" ] && [ ! -s "$directory/previous-boot-journal.txt" ]; then
        mv "$directory/previous-boot-journal.partial" "$directory/previous-boot-journal.txt"
      else
        rm -f "$directory/previous-boot-journal.partial"
      fi
    fi
    if [ -e "$directory/journal-collected" ] && [ -e "$directory/pstore-collected" ]; then
      touch "$directory/previous-boot-collected"
    fi
  done
  retention
}

KEYSTONE_POWER_EVENT_EC_DEVICE="${KEYSTONE_POWER_EVENT_EC_DEVICE:-/dev/cros_ec}"
if [ "${1:-}" = boot ]; then
  collect_previous_boot
  exit 0
fi

record_file() {
  source_path="$1"
  destination="$2"

  if [ -r "$source_path" ]; then
    timeout 1s head -c 65536 "$source_path" > "$destination" 2>&1 || printf 'ERROR: timed out or could not read %s\n' "$source_path" > "$destination"
  else
    printf 'UNAVAILABLE: %s\n' "$source_path" > "$destination"
  fi
}

record_directory_values() {
  source_directory="$1"
  destination="$2"

  : > "$destination"
  if [ ! -d "$source_directory" ]; then
    printf 'UNAVAILABLE: %s\n' "$source_directory" > "$destination"
    return
  fi

  found=false
  while IFS= read -r source_path; do
    found=true
    printf '== %s ==\n' "${source_path#"$sys_root"}" >> "$destination"
    timeout 1s head -c 65536 "$source_path" >> "$destination" 2>&1 || printf 'ERROR: timed out or could not read %s\n' "$source_path" >> "$destination"
  done < <(find "$source_directory" -mindepth 1 -maxdepth 1 -type f -print 2>/dev/null | sort)

  if [ "$found" = false ]; then
    printf 'EMPTY: %s\n' "$source_directory" > "$destination"
  fi
}

record_power_supplies() {
  destination="$1"
  : > "$destination"

  found=false
  for supply in "$sys_root"/class/power_supply/*; do
    [ -d "$supply" ] || continue
    found=true
    printf '== %s ==\n' "$(basename "$supply")" >> "$destination"
    if [ -r "$supply/uevent" ]; then
      timeout 1s head -c 65536 "$supply/uevent" >> "$destination" 2>&1 || printf 'ERROR: timed out or could not read %s/uevent\n' "$supply" >> "$destination"
    else
      printf 'UNAVAILABLE: %s/uevent\n' "$supply" >> "$destination"
    fi
  done

  if [ "$found" = false ]; then
    printf 'EMPTY: %s/class/power_supply\n' "$sys_root" > "$destination"
  fi
}

record_lid_and_dock() {
  destination="$1"
  : > "$destination"

  printf '== login1 LidClosed ==\n' >> "$destination"
  timeout 1s "$busctl_command" --timeout=2s get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager LidClosed >> "$destination" 2>&1 || printf 'UNAVAILABLE\n' >> "$destination"
  printf '== login1 Docked ==\n' >> "$destination"
  timeout 1s "$busctl_command" --timeout=2s get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager Docked >> "$destination" 2>&1 || printf 'UNAVAILABLE\n' >> "$destination"

  for state_file in "$proc_root"/acpi/button/lid/*/state "$sys_root"/devices/platform/dock.*/docked; do
    [ -e "$state_file" ] || continue
    printf '== %s ==\n' "$state_file" >> "$destination"
    timeout 1s head -c 65536 "$state_file" >> "$destination" 2>&1 || printf 'ERROR: timed out or could not read %s\n' "$state_file" >> "$destination"
  done
}

record_wakeup_devices() {
  destination="$1"
  : > "$destination"

  found=false
  for bus in pci usb; do
    for wakeup_file in "$sys_root"/bus/"$bus"/devices/*/power/wakeup; do
      [ -r "$wakeup_file" ] || continue
      [ "$(timeout 1s tr -d '[:space:]' < "$wakeup_file" 2>/dev/null)" = enabled ] || continue
      found=true
      device_directory="${wakeup_file%/power/wakeup}"
      printf '== %s:%s ==\n' "$bus" "$(basename "$device_directory")" >> "$destination"
      printf 'path=%s\n' "$(readlink -f "$device_directory" 2>/dev/null || printf '%s' "$device_directory")" >> "$destination"
      if [ -L "$device_directory/driver" ]; then
        printf 'driver=%s\n' "$(basename "$(readlink -f "$device_directory/driver")")" >> "$destination"
      else
        printf 'driver=UNAVAILABLE\n' >> "$destination"
      fi
      printf 'wakeup=enabled\n' >> "$destination"
      if [ -r "$device_directory/uevent" ]; then
        timeout 1s head -c 65536 "$device_directory/uevent" >> "$destination" 2>&1 || printf 'ERROR: timed out or could not read %s/uevent\n' "$device_directory" >> "$destination"
      fi
    done
  done

  if [ "$found" = false ]; then
    printf 'NONE: no PCI or USB device has power/wakeup enabled\n' > "$destination"
  fi
}

record_wakeup_irq() {
  destination_directory="$1"
  wakeup_irq_file="$sys_root/power/pm_wakeup_irq"
  record_file "$wakeup_irq_file" "$destination_directory/pm_wakeup_irq.txt"

  wakeup_irq="$(timeout 1s tr -d '[:space:]' < "$wakeup_irq_file" 2>/dev/null || true)"
  : > "$destination_directory/pm_wakeup_irq_interrupt.txt"
  if [[ "$wakeup_irq" =~ ^[0-9]+$ ]] && [ -r "$proc_root/interrupts" ]; then
    grep -E "^[[:space:]]*${wakeup_irq}:" "$proc_root/interrupts" > "$destination_directory/pm_wakeup_irq_interrupt.txt" 2>&1 \
      || printf 'NO MATCH: IRQ %s in %s/interrupts\n' "$wakeup_irq" "$proc_root" > "$destination_directory/pm_wakeup_irq_interrupt.txt"
  else
    printf 'UNAVAILABLE: valid pm_wakeup_irq or %s/interrupts\n' "$proc_root" > "$destination_directory/pm_wakeup_irq_interrupt.txt"
  fi
}

record_snapshot() {
  destination_directory="$1"
  mkdir -p "$destination_directory"

  record_file "$proc_root/meminfo" "$destination_directory/meminfo.txt"
  record_file "$proc_root/swaps" "$destination_directory/swaps.txt"
  record_file "$sys_root/class/dmi/id/bios_version" "$destination_directory/bios_version.txt"
  record_file "$sys_root/class/dmi/id/bios_date" "$destination_directory/bios_date.txt"
  record_framework_ec "$destination_directory/framework_ec"
  record_wakeup_irq "$destination_directory"
  record_directory_values "$sys_root/power/suspend_stats" "$destination_directory/suspend_stats.txt"
  record_file "$debug_root/amd_pmc/s0ix_stats" "$destination_directory/amd_pmc_s0ix_stats.txt"
  record_file "$debug_root/amd_pmc/smu_fw_info" "$destination_directory/amd_pmc_smu_fw_info.txt"
  record_file "$debug_root/amd_pmc/amd_pmc_idlemask" "$destination_directory/amd_pmc_idlemask.txt"
  record_file "$debug_root/wakeup_sources" "$destination_directory/wakeup_sources.txt"
  record_directory_values "$sys_root/firmware/acpi/interrupts" "$destination_directory/acpi_interrupts.txt"
  record_lid_and_dock "$destination_directory/lid_and_dock.txt"
  record_power_supplies "$destination_directory/power_supplies.txt"
  record_wakeup_devices "$destination_directory/enabled_wakeup_devices.txt"
}

new_event_directory() {
  action="$1"
  safe_action="$(printf '%s' "$action" | tr -c 'A-Za-z0-9._-' '_')"
  timestamp="$(date --utc +%Y%m%dT%H%M%S.%NZ)"
  event_directory="$state_root/${timestamp}-${safe_action}-$$"
  mkdir -p "$event_directory"
  chmod 0700 "$event_directory"
  printf '%s\n' "$event_directory"
}

record_metadata() {
  event_directory="$1"
  phase="$2"
  action="$3"
  {
    printf 'phase=%s\n' "$phase"
    printf 'action=%s\n' "$action"
    printf 'systemd_sleep_action=%s\n' "${SYSTEMD_SLEEP_ACTION:-}"
    printf 'captured_at=%s\n' "$(date --utc --iso-8601=ns)"
    printf 'boot_id='
    cat "$proc_root/sys/kernel/random/boot_id" 2>/dev/null || printf 'UNAVAILABLE\n'
    printf 'kernel=%s\n' "$(uname -srvo)"
  } >> "$event_directory/metadata.txt"
}

phase="${1:-}"
action="${2:-unknown}"
mkdir -p "$state_root" "$run_root"
chmod 0700 "$state_root" "$run_root"

case "$phase" in
  pre)
    event_directory="$(new_event_directory "$action")"
    printf '%s\n' "$boot_id" > "$event_directory/boot-id"
    printf '%s\n' "$action" > "$event_directory/action"
    printf '%s\n' "$event_directory" > "$run_root/current-$action"
    record_metadata "$event_directory" pre "$action"
    retention
    record_snapshot "$event_directory/before"
    ;;
  post)
    event_directory=""
    if [ -r "$run_root/current-$action" ]; then
      event_directory="$(head -n 1 "$run_root/current-$action")"
    fi
    case "$event_directory" in
      "$state_root"/*) [ -d "$event_directory" ] || event_directory="" ;;
      *) event_directory="" ;;
    esac
    if [ -z "$event_directory" ]; then
      for candidate in "$state_root"/*; do
        [ -d "$candidate" ] || continue
        event_returned "$candidate" && continue
        [ "$(event_value "$candidate" boot-id boot_id)" = "$boot_id" ] || continue
        [ "$(event_value "$candidate" action action)" = "$action" ] || continue
        event_directory="$candidate"
      done
    fi
    if [ -z "$event_directory" ]; then
      event_directory="$(new_event_directory "orphan-${action}")"
    fi
    # A returned sleep is complete even if the diagnostic reads time out.
    touch "$event_directory/completed"
    record_metadata "$event_directory" post "$action"
    record_snapshot "$event_directory/after"
    rm -f "$run_root/current-$action"
    retention
    ;;
  *)
    printf 'Usage: %s {pre|post} [suspend|hibernate|hybrid-sleep|suspend-then-hibernate]\n' "$0" >&2
    ;;
esac

# A diagnostic failure MUST NOT prevent systemd from entering or leaving sleep.
exit 0
