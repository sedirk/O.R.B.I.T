param(
    [ValidateRange(1, 65535)]
    [int]$Port = $(if ($env:ORBIT_WEB_PORT) { $env:ORBIT_WEB_PORT } else { 8765 })
)
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "resolve_orbit_python.ps1")
$python = Resolve-OrbitPython

# Match only the selected interpreter, web port, and directly attached IPv4
# subnets on trusted network profiles. The server further filters each peer.
$ruleName = "O.R.B.I.T. Web GUI $Port"
$policy = @{
    Enabled = "True"
    Direction = "Inbound"
    Action = "Allow"
    Profile = @("Private", "Domain")
    Protocol = "TCP"
    LocalPort = $Port
    Program = $python
    RemoteAddress = "LocalSubnet4"
    InterfaceType = @("Wired", "Wireless")
    EdgeTraversalPolicy = "Block"
}
$existing = @(Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)
if ($existing.Count -gt 1) { throw "Multiple rules named $ruleName. Check Windows Firewall." }
if ($existing.Count -eq 1) {
    Set-NetFirewallRule -Name $existing[0].Name @policy
} else {
    New-NetFirewallRule -Name "ORBIT-Web-$Port" -DisplayName $ruleName @policy | Out-Null
}
$rule = Get-NetFirewallRule -DisplayName $ruleName
$rule | Format-List DisplayName, Enabled, Direction, Action, Profile
$rule | Get-NetFirewallAddressFilter | Format-List RemoteAddress
$rule | Get-NetFirewallApplicationFilter | Format-List Program
