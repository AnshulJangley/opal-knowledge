# Register the weekly audit-seal scheduled task (roadmap item 14).
#
# Run once, from this directory:
#   powershell -ExecutionPolicy Bypass -File install-seal-task.ps1
#
# Creates the task opal-audit-seal-weekly -> runs seal-audit.ps1 every Sunday
# at 03:17 (an off-peak minute that does not collide with the :00/:30 herd).
# Env is NOT inherited into the task action; configure the seal script's
# defaults or bake ROUTER_SEAL_URL/ROUTER_SEAL_OUT_DIR into the action below
# if the router is not at the default 127.0.0.1:8060.
#
# Alternative: import the reviewable XML instead --
#   schtasks /Create /TN opal-audit-seal-weekly /XML opal-audit-seal-weekly.xml /F

$ErrorActionPreference = 'Stop'

$taskName = 'opal-audit-seal-weekly'
$here     = Split-Path -Parent $MyInvocation.MyCommand.Path
$script   = Join-Path $here 'seal-audit.ps1'

$action   = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -ExecutionPolicy Bypass -File "{0}"' -f $script)
$trigger  = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At '03:17AM'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Description 'Weekly seal of the opal router audit ledger' -Force | Out-Null

Write-Output ("Registered {0} -- runs seal-audit.ps1 every Sunday 03:17." -f $taskName)
