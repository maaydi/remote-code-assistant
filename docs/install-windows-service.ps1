param(
    [Parameter(Mandatory)] [string] $ProjectsRoot,  # folder whose Git repositories are served
    [string] $Rca = (Get-Command rca).Source,
    [int] $Port = 8765,
    [string] $Name = "rca-server"
)
# Registers `rca server` with NSSM if available, otherwise as a Scheduled Task at start-up.
# Set RCA_TOKEN (machine scope) or use `rca token create` before starting.
$arguments = "server --projects-root `"$ProjectsRoot`" --port $Port"
$nssm = Get-Command nssm -ErrorAction SilentlyContinue
if ($nssm) {
    & nssm install $Name $Rca $arguments
    & nssm set $Name Start SERVICE_AUTO_START
    & nssm set $Name AppExit Default Restart
    & nssm start $Name
} else {
    $action = New-ScheduledTaskAction -Execute $Rca -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $settings = New-ScheduledTaskSettingsSet -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $trigger -Settings $settings -RunLevel Limited
    Start-ScheduledTask -TaskName $Name
}
