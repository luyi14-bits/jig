# SPDX-License-Identifier: LicenseRef-MITNC-1.0
param([int]$NativeId, [int]$Phase, [int]$Port, [string]$Evidence)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class WindowCapture {
    [DllImport("user32.dll")]
    public static extern bool PrintWindow(IntPtr hwnd, IntPtr hdc, uint flags);
}
"@
function Wait-JigControl([string]$Name, [string]$Type = 'Text', [bool]$Contains = $false) {
    $until = [DateTime]::UtcNow.AddSeconds(12)
    do {
        try {
            $handle = (Get-Process -Id $NativeId).MainWindowHandle
            if ($handle) {
                $script:Window = [System.Windows.Automation.AutomationElement]::FromHandle($handle)
                $tree = $script:Window.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
                foreach ($control in $tree) {
                    $current = $control.Current
                    if ($current.ControlType.ProgrammaticName -ne "ControlType.$Type") { continue }
                    if (($current.Name -eq $Name -or ($Contains -and $current.Name.Contains($Name))) -and $current.IsEnabled) {
                        return $control
                    }
                }
            }
        } catch [System.Windows.Automation.ElementNotAvailableException] {}
        Start-Sleep -Milliseconds 75
    } until ([DateTime]::UtcNow -gt $until)
    $tail = $tree | Select-Object -Last 16 | ForEach-Object { $_.Current.ControlType.ProgrammaticName + ' ' + $_.Current.Name }
    throw "Cannot find $Type $Name. Recent controls: $($tail -join ' / ')"
}
function Invoke-JigButton([string]$Name) {
    $item = Wait-JigControl $Name 'Button'
    $item.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
}
function Enter-JigText([string]$Name, [string]$Text) {
    $item = Wait-JigControl $Name 'Edit'
    $item.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($Text)
}
function Toggle-JigGate {
    $item = Wait-JigControl '编码' 'CheckBox'
    $item.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Toggle()
}
function Submit-JigTask([string]$Text) {
    Enter-JigText '输入本次任务' $Text
    Invoke-JigButton '发送'
}
function Save-JigEvidence([string]$Name) {
    if (!$Evidence) { return }
    $rect = $script:Window.Current.BoundingRectangle
    $img = [Drawing.Bitmap]::new([int]$rect.Width, [int]$rect.Height)
    $graphics = [Drawing.Graphics]::FromImage($img)
    $dc = $graphics.GetHdc()
    try {
        if (![WindowCapture]::PrintWindow((Get-Process -Id $NativeId).MainWindowHandle, $dc, 2)) { return }
    } finally {
        $graphics.ReleaseHdc($dc)
        $graphics.Dispose()
    }
    $img.Save((Join-Path $Evidence "$Name.png"), [Drawing.Imaging.ImageFormat]::Png)
    $img.Dispose()
}
try {
    $null = Wait-JigControl '已加载 11 个技能'
    Write-Output "Native launch with 11 skills"
    if ($Phase -eq 1) {
        Toggle-JigGate
        Submit-JigTask "离线验证 'quoted' 中文"
        $null = Wait-JigControl '批准并继续' 'Button'
        $null = Wait-JigControl '需求 → 规格' 'Text' $true
        Save-JigEvidence 'pending'
        Write-Output "Stopped at coding approval after two nodes"
        return
    }
    Invoke-JigButton '批准并继续'
    $null = Wait-JigControl '需求 → 规格 → 编码 → 验收' 'Text' $true
    $null = Wait-JigControl '[离线演示] [Mock]' 'Text' $true
    Write-Output "Resumed from another process with a mock result after four nodes"
    Toggle-JigGate
    Submit-JigTask '拒绝测试'
    Invoke-JigButton '拒绝并停止'
    $null = Wait-JigControl '[已拒绝] 已拒绝并停止后续步骤。'
    Save-JigEvidence 'rejected'
    Write-Output "Rejected a pending execution"
    Toggle-JigGate
    Submit-JigTask '停止测试'
    Invoke-JigButton '停止执行'
    $null = Wait-JigControl '已停止本地执行' 'Text' $true
    Write-Output "Stopped a running request"
    Invoke-JigButton '设置'
    Invoke-JigButton 'MCP 工具'
    Enter-JigText '服务名称' 'Local fixture'
    Enter-JigText 'https://example.com/mcp' "http://127.0.0.1:$Port/mcp"
    Invoke-JigButton '保存地址'
    Invoke-JigButton '检查连接并获取工具'
    $combo = Wait-JigControl '选择 MCP 工具' 'ComboBox'
    $combo.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern).Expand()
    $option = Wait-JigControl 'echo' 'ListItem'
    $option.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select()
    Enter-JigText 'JSON 工具参数' '{"text":"hello"}'
    Invoke-JigButton '调用所选工具'
    $null = Wait-JigControl 'local echo: hello'
    Save-JigEvidence 'mcp'
    Invoke-JigButton '移除'
    $null = Wait-JigControl '地址已移除。'
    Write-Output "MCP discovery, one explicit tool call and address removal"
} catch {
    Save-JigEvidence 'failure'
    throw
}
