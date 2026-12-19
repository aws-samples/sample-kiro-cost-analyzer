<#
.SYNOPSIS
  Build an Excel usage report (by user, by month, by area) from a deployed Kiro Cost Analyzer.

.DESCRIPTION
  PowerShell port of usage_report.py for Windows PCs without Python. It needs only
  Windows PowerShell 5.1 (built into Windows 10/11); Excel does not have to be installed
  to create the file.

  The workbook has the same sheets and layout as the Python script:
    Summary            period, account totals and the monthly account table
    Users              one row per user; fill in the yellow "Area / Team" column
    Credits by month   user x month credits (area comes from the Users sheet)
    Messages by month  user x month messages
    By area            credits per area and month, live SUMIFS formulas

  Edit the "Area / Team" column (Users sheet, column F) or the area list in the "By area"
  sheet and the totals update by themselves. Pass the previous report with -Areas to keep
  the areas you already typed (reports from usage_report.py work too).

  Admin access is required (the endpoints are admin-only). You are asked for your KCA
  e-mail and password; they are used for one sign-in and never stored.

.PARAMETER Site       CloudFront URL of the app (or set KCA_SITE).
.PARAMETER Start      First day, yyyy-MM-dd. Asked for when omitted (default: first day of the month 5 months ago).
.PARAMETER End        Last day, yyyy-MM-dd. Asked for when omitted (default: today).
.PARAMETER Areas      Previous report (.xlsx) whose Area / Team column is reused.
.PARAMETER Out        Output file (default: kiro-usage-report_<start>_<end>.xlsx).
.PARAMETER TokenFile  File with a token, instead of typing e-mail and password (or set KCA_TOKEN).
.PARAMETER ApiUrl     Override the API URL (with -Region and -ClientId skips reading the site).
.PARAMETER Region     Override the Cognito region.
.PARAMETER ClientId   Override the Cognito app client id.

.EXAMPLE
  .\usage_report.ps1 -Site https://dxxxxxxxx.cloudfront.net -Start 2026-08-01 -Areas previous.xlsx
#>
[CmdletBinding()]
param(
    [string]$Site = $env:KCA_SITE,
    [string]$Start,
    [string]$End,
    [string]$Areas,
    [string]$Out,
    [string]$TokenFile,
    [string]$ApiUrl,
    [string]$Region,
    [string]$ClientId
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
$ProgressPreference = 'SilentlyContinue'   # hides download bars (also much faster in Windows PowerShell 5.1)
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }
Add-Type -AssemblyName System.IO.Compression
$script:Inv = [Globalization.CultureInfo]::InvariantCulture
$script:Utf8 = New-Object System.Text.UTF8Encoding($false)

# Layout contract shared with usage_report.py: the Users sheet is the second sheet,
# column A is the user id and column F is "Area / Team".
$UsersSheet = 'Users'
$SpareAreaRows = 15
$TierNote = "Tier is each user's current plan, not a history."
$FirstMonthCol = 2

# -- Small helpers ----------------------------------------------------------------------

function Fail([string]$Message) { throw [System.InvalidOperationException]::new($Message) }

function Num($x) { ([double]$x).ToString('R', $script:Inv) }

function AsDate($v) {
    if ($null -eq $v) { return '' }
    if ($v -is [datetime]) { return $v.ToString('yyyy-MM-dd', $script:Inv) }
    $s = [string]$v
    if ($s.Length -ge 10) { return $s.Substring(0, 10) }
    return $s
}

function AsText($v) {
    if ($null -eq $v) { return '' }
    if ($v -is [datetime]) { return $v.ToString('yyyy-MM', $script:Inv) }
    return [string]$v
}

function Get-Prop($obj, [string]$name) {
    if ($null -eq $obj) { return $null }
    $p = $obj.PSObject.Properties[$name]
    if ($p) { return $p.Value }
    return $null
}

function ColName([int]$i) {
    $s = ''
    $n = $i + 1
    while ($n -gt 0) {
        $m = ($n - 1) % 26
        $s = ([string][char](65 + $m)) + $s
        $n = [math]::Floor(($n - 1) / 26)
    }
    return $s
}

function Esc([string]$s) {
    if ($null -eq $s) { return '' }
    $s = [regex]::Replace($s, '[\x00-\x08\x0B\x0C\x0E-\x1F]', '')
    return [Security.SecurityElement]::Escape($s)
}

# -- HTTP and authentication ------------------------------------------------------------

function Get-StatusCode($err) {
    try {
        $resp = $err.Exception.Response
        if ($null -ne $resp) { return [int]$resp.StatusCode }
    } catch { }
    return 0
}

function Read-Settings([string]$SiteUrl) {
    $SiteUrl = $SiteUrl.TrimEnd('/')
    if (-not $SiteUrl.StartsWith('https://')) { Fail "Only https URLs are accepted: $SiteUrl" }
    $html = (Invoke-WebRequest -Uri ($SiteUrl + '/') -UseBasicParsing).Content
    foreach ($m in [regex]::Matches($html, 'src="(/assets/[^"]+\.js)"')) {
        $js = (Invoke-WebRequest -Uri ($SiteUrl + $m.Groups[1].Value) -UseBasicParsing).Content
        $api = [regex]::Match($js, 'https://[a-z0-9]+\.execute-api\.[a-z0-9-]+\.amazonaws\.com/[A-Za-z0-9_-]+')
        $pool = [regex]::Match($js, 'UserPoolId:\s*[`''"]([a-z0-9-]+_[A-Za-z0-9]+)[`''"]')
        $cid = [regex]::Match($js, 'ClientId:\s*[`''"]([a-z0-9]+)[`''"]')
        if ($api.Success -and $pool.Success -and $cid.Success) {
            return @{ Api = $api.Value; Region = $pool.Groups[1].Value.Split('_')[0]; ClientId = $cid.Groups[1].Value }
        }
    }
    Fail 'Could not read the API and login settings from the site. Pass -ApiUrl, -Region and -ClientId.'
}

function Get-IdToken([string]$Region, [string]$ClientId) {
    $email = (Read-Host 'KCA e-mail').Trim()
    $secure = Read-Host 'Password (not stored)' -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    $body = @{
        AuthFlow       = 'USER_PASSWORD_AUTH'
        ClientId       = $ClientId
        AuthParameters = @{ USERNAME = $email; PASSWORD = $password }
    } | ConvertTo-Json -Depth 4
    $headers = @{ 'X-Amz-Target' = 'AWSCognitoIdentityProviderService.InitiateAuth' }
    try {
        $resp = Invoke-RestMethod -Uri "https://cognito-idp.$Region.amazonaws.com/" -Method Post `
            -ContentType 'application/x-amz-json-1.1' -Headers $headers -Body $body
    } catch {
        Fail 'Login failed. Check the e-mail and password, or use -TokenFile.'
    }
    $auth = Get-Prop $resp 'AuthenticationResult'
    if ($null -eq $auth) {
        Fail ("Login needs an extra step ($(Get-Prop $resp 'ChallengeName')). " +
              'Log in once in the web app, or use -TokenFile.')
    }
    return $auth.IdToken
}

function Invoke-Api([string]$Path, [hashtable]$Query) {
    $qs = ''
    if ($Query -and $Query.Count -gt 0) {
        $pairs = foreach ($k in $Query.Keys) {
            [Uri]::EscapeDataString([string]$k) + '=' + [Uri]::EscapeDataString([string]$Query[$k])
        }
        $qs = '?' + ($pairs -join '&')
    }
    $url = $script:ApiBase + $Path + $qs
    for ($i = 0; ; $i++) {
        try {
            return Invoke-RestMethod -Uri $url -Method Get -Headers @{ Authorization = "Bearer $($script:Token)" }
        } catch {
            $code = Get-StatusCode $_
            if (@(429, 502, 503, 504) -contains $code -and $i -lt 3) {
                Start-Sleep -Seconds ([math]::Pow(2, $i))
                continue
            }
            if ($code -eq 401 -or $code -eq 403) {
                Fail 'Not authorized (expired token or not an admin). Sign in again.'
            }
            $ex = New-Object System.Exception("HTTP $code calling $Path")
            $ex.Data['Status'] = $code
            throw $ex
        }
    }
}

# -- Data collection and aggregation ----------------------------------------------------

function Get-Months([string]$From, [string]$To) {
    $y = [int]$From.Substring(0, 4); $m = [int]$From.Substring(5, 2)
    $ey = [int]$To.Substring(0, 4); $em = [int]$To.Substring(5, 2)
    $out = New-Object System.Collections.ArrayList
    while (($y -lt $ey) -or ($y -eq $ey -and $m -le $em)) {
        [void]$out.Add(('{0:0000}-{1:00}' -f $y, $m))
        $m++
        if ($m -gt 12) { $m = 1; $y++ }
    }
    return , $out.ToArray()
}

function Get-Inputs([string]$From, [string]$To) {
    $users = New-Object System.Collections.ArrayList
    $token = $null
    do {
        $q = @{ limit = '50' }
        if ($token) { $q['nextToken'] = $token }
        $page = Invoke-Api '/api/usage' $q
        foreach ($u in @(Get-Prop $page 'users')) { if ($u) { [void]$users.Add($u) } }
        $token = Get-Prop $page 'nextToken'
    } while ($token)

    $account = Invoke-Api '/api/usage/account' @{ startDate = $From; endDate = $To; granularity = 'month' }
    $daily = @{}
    $withData = New-Object System.Collections.ArrayList
    $n = 0
    foreach ($u in $users) {
        $n++
        Write-Host -NoNewline ("`rReading users $n of $($users.Count)")
        $id = [Uri]::EscapeDataString([string]$u.userId)
        try {
            $detail = Invoke-Api "/api/usage/$id/details" @{ startDate = $From; endDate = $To }
        } catch {
            if ($_.Exception.Data['Status'] -eq 404) { continue }   # no data in the period
            throw
        }
        $rows = @(Get-Prop $detail 'dailyUsage')
        if ($rows.Count -gt 0 -and $rows[0]) {
            $daily[[string]$u.userId] = $rows
            [void]$withData.Add($u)
        }
    }
    Write-Host ''
    return @{ Users = $withData; Daily = $daily; Account = $account }
}

function Get-Aggregate($inputs, [string[]]$months) {
    $rows = New-Object System.Collections.ArrayList
    foreach ($u in $inputs.Users) {
        $uid = [string]$u.userId
        $per = @{}
        foreach ($m in $months) { $per[$m] = @{ credits = 0.0; overage = 0.0; messages = 0.0; interactions = 0.0 } }
        foreach ($d in $inputs.Daily[$uid]) {
            $key = (AsDate $d.date).Substring(0, 7)
            if (-not $per.ContainsKey($key)) { continue }
            $b = $per[$key]
            $b.credits += [double](Get-Prop $d 'credits')
            $b.overage += [double](Get-Prop $d 'overageCredits')
            $b.messages += [double](Get-Prop $d 'messages')
            $b.interactions += [double](Get-Prop $d 'interactions')
        }
        $name = Get-Prop $u 'displayName'; if (-not $name) { $name = $uid }
        $tier = Get-Prop $u 'subscriptionTier'
        [void]$rows.Add([pscustomobject]@{
            userId       = $uid
            name         = [string]$name
            username     = [string](Get-Prop $u 'userName')
            tier         = [string]$tier
            lastActive   = (AsDate (Get-Prop $u 'lastActiveDate'))
            monthly      = $per
            credits      = [double](($months | ForEach-Object { $per[$_].credits } | Measure-Object -Sum).Sum)
            overage      = [double](($months | ForEach-Object { $per[$_].overage } | Measure-Object -Sum).Sum)
            messages     = [double](($months | ForEach-Object { $per[$_].messages } | Measure-Object -Sum).Sum)
            interactions = [double](($months | ForEach-Object { $per[$_].interactions } | Measure-Object -Sum).Sum)
        })
    }
    return , @($rows | Sort-Object -Property credits -Descending)
}

# -- Minimal .xlsx writer (OOXML + System.IO.Compression) ---------------------------------

function New-Sheet([string]$Name) {
    return @{
        Name = $Name; Cells = @{}; Widths = @(); Freeze = $false
        Filter = $null; Merges = (New-Object System.Collections.ArrayList)
    }
}

function Set-Cell($Sheet, [int]$R, [int]$C, [string]$Kind, $Value, [int]$Style = 0, [string]$Formula = '') {
    if (-not $Sheet.Cells.ContainsKey($R)) { $Sheet.Cells[$R] = @{} }
    $Sheet.Cells[$R][$C] = @{ K = $Kind; V = $Value; S = $Style; F = $Formula }
}

# Styles: 0 default, 1 header, 2 number 0.00, 3 integer, 4 input (yellow), 5 bold, 6 title,
#         7 bold number with top border, 8 bold label with top border, 9 note (gray italic)
function Write-SheetXml($Sheet) {
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    [void]$sb.Append('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
    [void]$sb.Append('<sheetViews><sheetView workbookViewId="0">')
    if ($Sheet.Freeze) {
        [void]$sb.Append('<pane xSplit="2" ySplit="1" topLeftCell="C2" activePane="bottomRight" state="frozen"/>')
        [void]$sb.Append('<selection pane="topRight"/><selection pane="bottomLeft"/><selection pane="bottomRight"/>')
    }
    [void]$sb.Append('</sheetView></sheetViews><sheetFormatPr defaultRowHeight="15"/>')
    if ($Sheet.Widths.Count -gt 0) {
        [void]$sb.Append('<cols>')
        foreach ($w in $Sheet.Widths) {
            [void]$sb.Append(('<col min="{0}" max="{1}" width="{2}" customWidth="1"/>' -f ($w[0] + 1), ($w[1] + 1), (Num $w[2])))
        }
        [void]$sb.Append('</cols>')
    }
    [void]$sb.Append('<sheetData>')
    foreach ($r in ($Sheet.Cells.Keys | Sort-Object)) {
        [void]$sb.Append('<row r="' + ($r + 1) + '">')
        foreach ($c in ($Sheet.Cells[$r].Keys | Sort-Object)) {
            $cell = $Sheet.Cells[$r][$c]
            $ref = (ColName $c) + ($r + 1)
            $s = ' s="' + $cell.S + '"'
            switch ($cell.K) {
                's' {
                    [void]$sb.Append('<c r="' + $ref + '"' + $s + ' t="inlineStr"><is><t xml:space="preserve">' + (Esc $cell.V) + '</t></is></c>')
                }
                'n' {
                    [void]$sb.Append('<c r="' + $ref + '"' + $s + '><v>' + (Num $cell.V) + '</v></c>')
                }
                'b' {
                    [void]$sb.Append('<c r="' + $ref + '"' + $s + '/>')
                }
                'f' {
                    if ($cell.V -is [string]) {
                        [void]$sb.Append('<c r="' + $ref + '"' + $s + ' t="str"><f>' + (Esc $cell.F) + '</f><v>' + (Esc $cell.V) + '</v></c>')
                    } else {
                        [void]$sb.Append('<c r="' + $ref + '"' + $s + '><f>' + (Esc $cell.F) + '</f><v>' + (Num $cell.V) + '</v></c>')
                    }
                }
            }
        }
        [void]$sb.Append('</row>')
    }
    [void]$sb.Append('</sheetData>')
    if ($Sheet.Filter) { [void]$sb.Append('<autoFilter ref="' + $Sheet.Filter + '"/>') }
    if ($Sheet.Merges.Count -gt 0) {
        [void]$sb.Append('<mergeCells count="' + $Sheet.Merges.Count + '">')
        foreach ($m in $Sheet.Merges) { [void]$sb.Append('<mergeCell ref="' + $m + '"/>') }
        [void]$sb.Append('</mergeCells>')
    }
    [void]$sb.Append('</worksheet>')
    return $sb.ToString()
}

$StylesXml = @'
<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="1"><numFmt numFmtId="164" formatCode="#,##0.00"/></numFmts>
<fonts count="4">
<font><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="14"/><name val="Calibri"/></font>
<font><i/><sz val="11"/><color rgb="FF595959"/><name val="Calibri"/></font>
</fonts>
<fills count="4">
<fill><patternFill patternType="none"/></fill>
<fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFD9E1F2"/><bgColor indexed="64"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFFFF2CC"/><bgColor indexed="64"/></patternFill></fill>
</fills>
<borders count="3">
<border><left/><right/><top/><bottom/><diagonal/></border>
<border><left style="thin"><color auto="1"/></left><right style="thin"><color auto="1"/></right><top style="thin"><color auto="1"/></top><bottom style="thin"><color auto="1"/></bottom><diagonal/></border>
<border><left/><right/><top style="thin"><color auto="1"/></top><bottom/><diagonal/></border>
</borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="10">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" applyBorder="1"/>
<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="164" fontId="1" fillId="0" borderId="2" xfId="0" applyNumberFormat="1" applyFont="1" applyBorder="1"/>
<xf numFmtId="0" fontId="1" fillId="0" borderId="2" xfId="0" applyFont="1" applyBorder="1"/>
<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>
'@

function Save-Xlsx([string]$Path, $Sheets) {
    $ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    $rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    $entries = [ordered]@{}

    $ct = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
        '<Default Extension="xml" ContentType="application/xml"/>' +
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
    for ($i = 1; $i -le $Sheets.Count; $i++) {
        $ct += '<Override PartName="/xl/worksheets/sheet' + $i + '.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    }
    $entries['[Content_Types].xml'] = $ct + '</Types>'

    $entries['_rels/.rels'] = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
        '<Relationship Id="rId1" Type="' + $rel + '/officeDocument" Target="xl/workbook.xml"/></Relationships>'

    $wb = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="' + $ns + '" xmlns:r="' + $rel + '"><sheets>'
    $wr = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    $names = ''
    for ($i = 1; $i -le $Sheets.Count; $i++) {
        $sh = $Sheets[$i - 1]
        $wb += '<sheet name="' + (Esc $sh.Name) + '" sheetId="' + $i + '" r:id="rId' + $i + '"/>'
        $wr += '<Relationship Id="rId' + $i + '" Type="' + $rel + '/worksheet" Target="worksheets/sheet' + $i + '.xml"/>'
        $entries["xl/worksheets/sheet$i.xml"] = Write-SheetXml $sh
        if ($sh.Filter) {
            $abs = ($sh.Filter -replace '([A-Z]+)(\d+)', '$$$1$$$2')
            $names += '<definedName name="_xlnm._FilterDatabase" localSheetId="' + ($i - 1) + '" hidden="1">' + (Esc ("'" + $sh.Name + "'!" + $abs)) + '</definedName>'
        }
    }
    $wb += '</sheets>'
    if ($names) { $wb += '<definedNames>' + $names + '</definedNames>' }
    $wb += '<calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>'
    $wr += '<Relationship Id="rId' + ($Sheets.Count + 1) + '" Type="' + $rel + '/styles" Target="styles.xml"/></Relationships>'
    $entries['xl/workbook.xml'] = $wb
    $entries['xl/_rels/workbook.xml.rels'] = $wr
    $entries['xl/styles.xml'] = $StylesXml

    if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Force }
    $fs = [IO.File]::Open($Path, [IO.FileMode]::Create, [IO.FileAccess]::Write)
    try {
        $zip = New-Object System.IO.Compression.ZipArchive($fs, [System.IO.Compression.ZipArchiveMode]::Create)
        try {
            foreach ($name in $entries.Keys) {
                $e = $zip.CreateEntry($name, [System.IO.Compression.CompressionLevel]::Optimal)
                $stream = $e.Open()
                try { $bytes = $script:Utf8.GetBytes($entries[$name]); $stream.Write($bytes, 0, $bytes.Length) }
                finally { $stream.Dispose() }
            }
        } finally { $zip.Dispose() }
    } finally { $fs.Dispose() }
}

# -- Reading areas from a previous report ------------------------------------------------

function Read-Areas([string]$Path) {
    $fs = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
    try {
        $zip = New-Object System.IO.Compression.ZipArchive($fs, [System.IO.Compression.ZipArchiveMode]::Read)
        try {
            $read = {
                param($name)
                $e = $zip.GetEntry($name)
                if ($null -eq $e) { return $null }
                $sr = New-Object IO.StreamReader($e.Open(), $script:Utf8)
                try { return $sr.ReadToEnd() } finally { $sr.Dispose() }
            }
            $main = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
            $relNs = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
            $wbText = & $read 'xl/workbook.xml'
            if (-not $wbText) { Fail "$Path does not look like a usage report." }
            $wbXml = New-Object Xml.XmlDocument; $wbXml.LoadXml($wbText)
            $nm = New-Object Xml.XmlNamespaceManager($wbXml.NameTable)
            $nm.AddNamespace('m', $main)
            $sheets = @($wbXml.SelectNodes('//m:sheets/m:sheet', $nm))
            if ($sheets.Count -lt 2) { Fail "$Path does not look like a usage report." }
            $rid = $sheets[1].GetAttribute('id', $relNs)

            $relXml = New-Object Xml.XmlDocument; $relXml.LoadXml((& $read 'xl/_rels/workbook.xml.rels'))
            $target = $null
            foreach ($r in $relXml.DocumentElement.ChildNodes) { if ($r.GetAttribute('Id') -eq $rid) { $target = $r.GetAttribute('Target') } }
            if (-not $target) { Fail "$Path does not look like a usage report." }
            $target = $target.TrimStart('/')
            if (-not $target.StartsWith('xl/')) { $target = 'xl/' + $target }

            $shared = New-Object System.Collections.ArrayList
            $ssText = & $read 'xl/sharedStrings.xml'
            if ($ssText) {
                $ssXml = New-Object Xml.XmlDocument; $ssXml.LoadXml($ssText)
                $snm = New-Object Xml.XmlNamespaceManager($ssXml.NameTable); $snm.AddNamespace('m', $main)
                foreach ($si in $ssXml.SelectNodes('//m:si', $snm)) {
                    $txt = ''
                    foreach ($t in $si.SelectNodes('.//m:t', $snm)) { $txt += $t.InnerText }
                    [void]$shared.Add($txt)
                }
            }

            $sheetXml = New-Object Xml.XmlDocument; $sheetXml.LoadXml((& $read $target))
            $cnm = New-Object Xml.XmlNamespaceManager($sheetXml.NameTable); $cnm.AddNamespace('m', $main)
            $byRow = @{}
            foreach ($c in $sheetXml.SelectNodes('//m:sheetData/m:row/m:c', $cnm)) {
                $mm = [regex]::Match($c.GetAttribute('r'), '^([A-Z]+)(\d+)$')
                if (-not $mm.Success) { continue }
                $col = $mm.Groups[1].Value; $row = [int]$mm.Groups[2].Value
                if ($row -lt 2 -or ($col -ne 'A' -and $col -ne 'F')) { continue }
                $t = $c.GetAttribute('t')
                $val = ''
                if ($t -eq 'inlineStr') {
                    foreach ($x in $c.SelectNodes('.//m:t', $cnm)) { $val += $x.InnerText }
                } else {
                    $vNode = $c.SelectSingleNode('m:v', $cnm)
                    if ($vNode) {
                        $val = $vNode.InnerText
                        if ($t -eq 's') { $val = $shared[[int]$val] }
                    }
                }
                if (-not $byRow.ContainsKey($row)) { $byRow[$row] = @{} }
                $byRow[$row][$col] = $val.Trim()
            }
            $areas = @{}
            foreach ($row in $byRow.Keys) {
                $r = $byRow[$row]
                if ($r.ContainsKey('A') -and $r['A'] -and $r.ContainsKey('F') -and $r['F']) { $areas[$r['A']] = $r['F'] }
            }
            return $areas
        } finally { $zip.Dispose() }
    } finally { $fs.Dispose() }
}

# -- Workbook layout (same as usage_report.py) ------------------------------------------

function New-ReportSheets($rows, [string[]]$months, $inputs, [hashtable]$areaMap, [string]$From, [string]$To) {
    $n = $rows.Count
    $lastRow = $n + 1
    $nm = $months.Count
    $areaOf = @{}
    foreach ($u in $rows) { $areaOf[$u.userId] = if ($areaMap.ContainsKey($u.userId)) { [string]$areaMap[$u.userId] } else { '' } }

    # Summary
    $ws = New-Sheet 'Summary'
    Set-Cell $ws 0 0 's' 'Kiro usage report' 6
    Set-Cell $ws 1 0 's' 'Period'; Set-Cell $ws 1 1 's' "$From to $To"
    Set-Cell $ws 2 0 's' 'Generated'; Set-Cell $ws 2 1 's' ((Get-Date).ToString('yyyy-MM-dd HH:mm', $script:Inv))
    Set-Cell $ws 3 0 's' 'Users with usage'; Set-Cell $ws 3 1 'n' $n 3
    Set-Cell $ws 5 0 's' 'Account totals by month (all users, from the account endpoint)' 5
    $i = 0
    foreach ($h in 'Month', 'Credits', 'Overage credits', 'Messages', 'Conversations') { Set-Cell $ws 6 $i 's' $h 1; $i++ }
    $r = 7
    foreach ($item in @(Get-Prop $inputs.Account 'timeline')) {
        if (-not $item) { continue }
        Set-Cell $ws $r 0 's' (AsText $item.period)
        Set-Cell $ws $r 1 'n' ([double](Get-Prop $item 'totalCredits')) 2
        Set-Cell $ws $r 2 'n' ([double](Get-Prop $item 'totalOverageCredits')) 2
        Set-Cell $ws $r 3 'n' ([double](Get-Prop $item 'totalMessages')) 3
        Set-Cell $ws $r 4 'n' ([double](Get-Prop $item 'totalConversations')) 3
        $r++
    }
    Set-Cell $ws ($r + 1) 0 's' ("The first and last month can be partial when the period does not start on day 1 or end on the last day. " +
        "Fill in 'Area / Team' on the Users sheet (yellow cells); the 'By area' sheet updates by itself.") 9
    [void]$ws.Merges.Add(('A{0}:E{1}' -f ($r + 2), ($r + 4)))
    Set-Cell $ws ($r + 4) 0 's' $TierNote 9
    [void]$ws.Merges.Add(('A{0}:E{0}' -f ($r + 5)))
    $ws.Widths = @(, @(0, 0, 34)) + @(, @(1, 4, 18))

    # Users
    $wu = New-Sheet $UsersSheet
    $heads = 'User ID', 'Name', 'Username / e-mail', 'Tier (current plan)', 'Last active', 'Area / Team',
             'Credits (period)', 'Overage credits', 'Messages', 'Interactions'
    for ($c = 0; $c -lt $heads.Count; $c++) { Set-Cell $wu 0 $c 's' $heads[$c] 1 }
    for ($i = 1; $i -le $n; $i++) {
        $u = $rows[$i - 1]
        Set-Cell $wu $i 0 's' $u.userId
        Set-Cell $wu $i 1 's' $u.name
        Set-Cell $wu $i 2 's' $u.username
        Set-Cell $wu $i 3 's' $u.tier
        Set-Cell $wu $i 4 's' $u.lastActive
        if ($areaOf[$u.userId]) { Set-Cell $wu $i 5 's' $areaOf[$u.userId] 4 } else { Set-Cell $wu $i 5 'b' $null 4 }
        Set-Cell $wu $i 6 'n' $u.credits 2
        Set-Cell $wu $i 7 'n' $u.overage 2
        Set-Cell $wu $i 8 'n' $u.messages 3
        Set-Cell $wu $i 9 'n' $u.interactions 3
    }
    $wu.Freeze = $true
    $wu.Filter = 'A1:J' + [math]::Max($n + 1, 2)
    $wu.Widths = @(, @(0, 0, 38)) + @(, @(1, 2, 30)) + @(, @(3, 4, 14)) + @(, @(5, 5, 24)) + @(, @(6, 9, 16))

    # Credits / Messages by month
    $makeByMonth = {
        param([string]$sheetName, [string]$key, [int]$fmt)
        $w = New-Sheet $sheetName
        Set-Cell $w 0 0 's' 'Name' 1
        Set-Cell $w 0 1 's' 'Area / Team' 1
        for ($j = 0; $j -lt $nm; $j++) { Set-Cell $w 0 ($FirstMonthCol + $j) 's' $months[$j] 1 }
        $totalCol = $FirstMonthCol + $nm
        Set-Cell $w 0 $totalCol 's' 'Total' 1
        $lastColName = ColName ($totalCol - 1)
        for ($i = 1; $i -le $n; $i++) {
            $u = $rows[$i - 1]
            Set-Cell $w $i 0 's' $u.name
            Set-Cell $w $i 1 'f' $areaOf[$u.userId] 0 ('IF({0}!F{1}="","",{0}!F{1})' -f $UsersSheet, ($i + 1))
            $sum = 0.0
            for ($j = 0; $j -lt $nm; $j++) {
                $v = $u.monthly[$months[$j]][$key]
                $sum += $v
                Set-Cell $w $i ($FirstMonthCol + $j) 'n' $v $fmt
            }
            Set-Cell $w $i $totalCol 'f' $sum $fmt ('SUM(C{0}:{1}{0})' -f ($i + 1), $lastColName)
        }
        Set-Cell $w ($n + 1) 0 's' 'Total' 8
        Set-Cell $w ($n + 1) 1 'b' $null 8
        for ($j = 0; $j -le $nm; $j++) {
            $col = $FirstMonthCol + $j
            $name = ColName $col
            $total = 0.0
            foreach ($u in $rows) {
                if ($j -lt $nm) { $total += $u.monthly[$months[$j]][$key] } else { $total += $u.$key }
            }
            Set-Cell $w ($n + 1) $col 'f' $total 7 ('SUM({0}2:{0}{1})' -f $name, $lastRow)
        }
        $w.Freeze = $true
        $w.Widths = @(, @(0, 0, 32)) + @(, @(1, 1, 22)) + @(, @(2, $totalCol, 14))
        return $w
    }
    $wc = & $makeByMonth 'Credits by month' 'credits' 2
    $wm = & $makeByMonth 'Messages by month' 'messages' 3

    # By area
    $wa = New-Sheet 'By area'
    Set-Cell $wa 0 0 's' 'Area / Team (type or edit names here)' 1
    for ($j = 0; $j -lt $nm; $j++) { Set-Cell $wa 0 (1 + $j) 's' $months[$j] 1 }
    Set-Cell $wa 0 (1 + $nm) 's' 'Total' 1
    $listed = @($areaOf.Values | Where-Object { $_ } | Sort-Object -Unique)
    $areaRows = $listed.Count + $SpareAreaRows
    $areaRange = "'Credits by month'!`$B`$2:`$B`$$lastRow"
    for ($i = 0; $i -lt $areaRows; $i++) {
        $r = $i + 1
        $name = if ($i -lt $listed.Count) { $listed[$i] } else { '' }
        if ($name) { Set-Cell $wa $r 0 's' $name 4 } else { Set-Cell $wa $r 0 'b' $null 4 }
        for ($j = 0; $j -lt $nm; $j++) {
            $col = ColName ($FirstMonthCol + $j)
            $cache = ''
            if ($name) {
                $cache = 0.0
                foreach ($u in $rows) { if ($areaOf[$u.userId] -ceq $name) { $cache += $u.monthly[$months[$j]].credits } }
            }
            $f = 'IF($A{0}="","",SUMIFS(''Credits by month''!{1}$2:{1}${2},{3},$A{0}))' -f ($r + 1), $col, $lastRow, $areaRange
            Set-Cell $wa $r (1 + $j) 'f' $cache 2 $f
        }
        $lastM = ColName $nm
        $tc = ''
        if ($name) {
            $tc = 0.0
            foreach ($u in $rows) { if ($areaOf[$u.userId] -ceq $name) { $tc += $u.credits } }
        }
        Set-Cell $wa $r (1 + $nm) 'f' $tc 2 ('IF($A{0}="","",SUM(B{0}:{1}{0}))' -f ($r + 1), $lastM)
    }
    $unR = $areaRows + 1; $totR = $areaRows + 2
    Set-Cell $wa $unR 0 's' 'Unassigned' 5
    Set-Cell $wa $totR 0 's' 'Total' 8
    for ($j = 0; $j -le $nm; $j++) {
        $col = ColName (1 + $j)
        $creditsCol = ColName ($FirstMonthCol + $j)
        $totalValue = 0.0; $assigned = 0.0
        foreach ($u in $rows) {
            $v = if ($j -lt $nm) { $u.monthly[$months[$j]].credits } else { $u.credits }
            $totalValue += $v
            if ($listed -ccontains $areaOf[$u.userId]) { $assigned += $v }
        }
        Set-Cell $wa $unR (1 + $j) 'f' ($totalValue - $assigned) 2 ('{0}{1}-SUM({0}2:{0}{2})' -f $col, ($totR + 1), ($areaRows + 1))
        Set-Cell $wa $totR (1 + $j) 'f' $totalValue 7 ("'Credits by month'!{0}{1}" -f $creditsCol, ($n + 2))
    }
    Set-Cell $wa ($totR + 2) 0 's' 'Type each area name exactly as in the Area / Team column of the Users sheet.' 9
    $wa.Widths = @(, @(0, 0, 36)) + @(, @(1, (1 + $nm), 14))

    return @($ws, $wu, $wc, $wm, $wa)
}

# -- Main ---------------------------------------------------------------------------------

function Read-DateValue([string]$Label, [string]$Default, [string]$Minimum = '') {
    while ($true) {
        $v = (Read-Host "$Label (yyyy-MM-dd) [$Default]").Trim()
        if (-not $v) { $v = $Default }
        $parsed = [datetime]::MinValue
        if (-not [datetime]::TryParseExact($v, 'yyyy-MM-dd', $script:Inv, [Globalization.DateTimeStyles]::None, [ref]$parsed)) {
            Write-Host 'Please use the format yyyy-MM-dd, for example 2026-08-01.'
            continue
        }
        if ($Minimum -and [string]::CompareOrdinal($v, $Minimum) -lt 0) {
            Write-Host "The end date cannot be before $Minimum."
            continue
        }
        return $v
    }
}

function Invoke-Main {
    $today = Get-Date
    $interactive = -not [Console]::IsInputRedirected
    if (-not $Start) {
        $d = $today.AddMonths(-5)
        $defaultStart = (Get-Date -Year $d.Year -Month $d.Month -Day 1).ToString('yyyy-MM-dd', $script:Inv)
        $Start = if ($interactive) { Read-DateValue 'Start date' $defaultStart } else { $defaultStart }
    }
    if (-not $End) {
        $defaultEnd = $today.ToString('yyyy-MM-dd', $script:Inv)
        $End = if ($interactive) { Read-DateValue 'End date' $defaultEnd $Start } else { $defaultEnd }
    }
    foreach ($pair in @(@('-Start', $Start), @('-End', $End))) {
        $parsed = [datetime]::MinValue
        if (-not [datetime]::TryParseExact($pair[1], 'yyyy-MM-dd', $script:Inv, [Globalization.DateTimeStyles]::None, [ref]$parsed)) {
            Fail "$($pair[0]) must be yyyy-MM-dd, got '$($pair[1])'"
        }
    }
    if ([string]::CompareOrdinal($Start, $End) -gt 0) { Fail '-Start must not be after -End' }

    if ($ApiUrl -and $Region -and $ClientId) {
        $settings = @{ Api = $ApiUrl; Region = $Region; ClientId = $ClientId }
    } else {
        if (-not $Site) { $Site = (Read-Host 'Site URL (https://<your-cloudfront-domain>)').Trim() }
        if (-not $Site) { Fail 'The site URL is required.' }
        $settings = Read-Settings $Site
        if ($ApiUrl) { $settings.Api = $ApiUrl }
        if ($Region) { $settings.Region = $Region }
        if ($ClientId) { $settings.ClientId = $ClientId }
    }
    if (-not $settings.Api.StartsWith('https://')) { Fail "Only https URLs are accepted: $($settings.Api)" }
    $script:ApiBase = $settings.Api.TrimEnd('/')

    $token = $env:KCA_TOKEN
    if ($TokenFile) { $token = Get-Content -LiteralPath $TokenFile -Raw }
    if ($token) { $script:Token = ($token.Trim() -replace '^(?i)bearer\s+', '').Trim() }
    else { $script:Token = Get-IdToken $settings.Region $settings.ClientId }

    $areaMap = @{}
    if ($Areas) { $areaMap = Read-Areas $Areas }
    $months = Get-Months $Start $End
    $inputs = Get-Inputs $Start $End
    $rows = Get-Aggregate $inputs $months
    $sheets = New-ReportSheets $rows $months $inputs $areaMap $Start $End

    if (-not $Out) { $Out = "kiro-usage-report_${Start}_${End}.xlsx" }
    $full = if ([IO.Path]::IsPathRooted($Out)) { $Out } else { Join-Path (Get-Location).Path $Out }
    Save-Xlsx $full $sheets
    $withArea = @($rows | Where-Object { $areaMap.ContainsKey($_.userId) }).Count
    Write-Host "Wrote ${full}: $($rows.Count) users, $($months.Count) months, $withArea with an area."
}

# Dot-sourcing (. .\usage_report.ps1) only loads the functions, which is how the tests use it.
if ($MyInvocation.InvocationName -ne '.') {
    try {
        Invoke-Main
    } catch {
        Write-Host ''
        Write-Host ("Error: " + $_.Exception.Message) -ForegroundColor Red
        exit 1
    }
}
