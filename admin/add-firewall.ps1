# Web2Pc-harness inbound firewall rule (auto-elevates via UAC when needed)
param(
    [int]$Port = 15673,
    [string]$RemoteAddress = 'LocalSubnet',
    [switch]$PauseOnExit
)

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin) {
    Write-Host "Administrator privileges required; requesting UAC elevation..."
    $argList = @(
        '-NoProfile',
        '-ExecutionPolicy', 'Bypass',
        '-File', ('"{0}"' -f $PSCommandPath),
        '-Port', $Port,
        '-RemoteAddress', ('"{0}"' -f $RemoteAddress),
        '-PauseOnExit'
    )
    try {
        $proc = Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $argList -Wait -PassThru
        exit $proc.ExitCode
    } catch {
        Write-Host ("Elevation failed or canceled: {0}" -f $_.Exception.Message) -ForegroundColor Red
        exit 1
    }
}

$name = "Web2Pc-harness $Port"
$exitCode = 0
try {
    $existing = Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "rule already exists: $name"
    } else {
        New-NetFirewallRule -DisplayName $name -Direction Inbound -Protocol TCP `
            -LocalPort $Port -Action Allow -Profile Private,Domain -RemoteAddress $RemoteAddress -ErrorAction Stop | Out-Null
        Write-Host "added rule: $name (TCP $Port, remote=$RemoteAddress)"
    }
    Get-NetFirewallRule -DisplayName $name -ErrorAction Stop | Format-Table DisplayName,Enabled,Direction,Action -AutoSize
} catch {
    Write-Host ("Failed to add firewall rule: {0}" -f $_.Exception.Message) -ForegroundColor Red
    $exitCode = 1
}

if ($PauseOnExit) {
    Read-Host "Press Enter to close" | Out-Null
}
exit $exitCode
