"""Explain quarterly estimates and missing data, then verify every changed cell."""
import collections
import json
from feishu_client import ROOT, Sheet, arguments
from estimate_quarterly import annual_quarters, seasonality, load_profit_rows, column_name


def annotations(rows, plan, profits, forecasts):
    estimates = collections.defaultdict(list)
    for item in plan['updates']:
        if not item.get('note'):
            estimates[item['row']].append(item)
    histories = collections.defaultdict(list)
    for item in profits:
        histories[item['SECURITY_CODE']].append(item)
    forecast_map = {(x['code'], int(x['year'])): x for x in forecasts}
    changes, reasons = [], collections.Counter()
    for rn, row in enumerate(rows, 1):
        if len(row) < 78 or not str(row[3]).endswith('.HK'):
            continue
        code = row[3][:5]
        parts = []
        if estimates[rn]:
            parts.append('估算备注：本行新增' + str(len(estimates[rn])) + '个季度模型估算，非券商单季一致预期。')
            methods = sorted({x['reason'] for x in estimates[rn] if x['year'] == 2026})
            parts.extend(methods)
            parts.append('2027/2028季度=相应FY经济通年度综合纯利×2024及2025同季度利润占全年比例的均值。')
            parts.append('历史要求两年完整且同币种、同会计准则/实体的季度累计报告，各季差分非负；同季占比年间变化不超过18个百分点（模型筛选假设）。')
            parts.append('年内剩余利润需为正；年度预测减已披露累计实际后按剩余季度历史权重分配，尾差来自四舍五入。')
            reason = '已补季度模型估算'
        else:
            if row[54] != '12-31':
                reason = '非12月年结，尚未可靠对齐财政年度与日历季度，暂不估算'
            else:
                records = histories[code]
                series = {}
                for year in (2024, 2025):
                    candidates = []
                    keys = {(x.get('ACCOUNT_STANDARD'), x.get('CURRENCY_CODE'), x.get('ORG_TYPE')) for x in records}
                    for key in keys:
                        subset = [x for x in records if (x.get('ACCOUNT_STANDARD'), x.get('CURRENCY_CODE'), x.get('ORG_TYPE')) == key and x.get('FISCAL_YEAR') == '12-31']
                        profile = annual_quarters(subset, year)
                        if profile:
                            candidates.append(profile)
                    series[year] = max(candidates, key=lambda x: x['standard'] or '') if candidates else None
                if not all(series.values()):
                    reason = '2024/2025缺少两年完整同口径且各季非负的季度利润序列（半年数不拆成单季）'
                elif seasonality(series) is None:
                    reason = '历史币种/会计口径不一致或季度占比年间变化超过18个百分点，季节性模型不适用'
                else:
                    reason = '年度预测不可用、非正或不足以覆盖已披露累计利润，保留缺口'
            parts.append('估算备注：' + reason + '。')
        reasons[reason] += 1
        for year in (2026, 2027, 2028):
            forecast = forecast_map.get((code, year))
            if not forecast:
                parts.append(f'FY{year}无可核验经济通年度预测。')
            elif not forecast.get('usable'):
                parts.append(f'FY{year}不用于拆分：' + '、'.join(forecast['issues']) + '。')
            elif forecast['profit_million_original'] <= 0:
                parts.append(f'FY{year}年度预测非正，未用正季节性模型拆分。')
        parts.append('预测源见BN，原币/单位见BO，券商数及日期见BS/BT；实际源为东方财富RPT_HKF10_FN_INCOME股东应占溢利，API数据未逐份核对公告。')
        parts.append('季度单位人民币亿元：原币百万利润÷100×6.680538÷每美元原币汇率；使用2026-10-29汇率快照。年度预测可能为调整后利润，与历史归母利润可比性待核验，所有推算值红字。')
        prefix = str(row[72] or '').split('；估算备注：')[0]
        note = prefix + '；' + ''.join(parts)
        quality = str(row[61]).replace('季度预测仍缺失，未均摊年度值。', '季度模型估算或缺失原因见BU；推算值红字，非券商单季一致预期。')
        for col, value in ((72, note), (61, quality)):
            if row[col] != value:
                changes.append({'row': rn, 'column': col, 'before': row[col], 'value': value})
    for rn, row in enumerate(rows, 1):
        if row and row[0] == '红色说明':
            changes.append({'row': rn, 'column': 1, 'before': row[1], 'value': '红字：缺失、暂定、预估及口径待核验。48家公司补入458个季度模型估算（2026Q3 30个、Q4 48个、2027/2028 380个），不是券商单季一致预期。其余244家公司保留季度预测缺口，逐行原因和模型口径见BU；年度预测原币、券商数及日期见BN:BZ。'})
    return changes, dict(reasons)


def apply(sheet, rows, changes):
    last = max(x['row'] for x in changes)
    live = sheet.read(f'A1:BZ{last}')
    for item in changes:
        if live[item['row']-1][item['column']] not in (item['before'], item['value']):
            raise RuntimeError('Online target changed; regenerate annotations before applying')
    # Group contiguous rows within each target column; do not overwrite intervening cells.
    for column in sorted({x['column'] for x in changes}):
        items = sorted((x for x in changes if x['column'] == column), key=lambda x: x['row'])
        groups = []
        for item in items:
            if not groups or groups[-1][-1]['row'] + 1 != item['row'] or len(groups[-1]) >= 80:
                groups.append([])
            groups[-1].append(item)
        name = column_name(column+1)
        for group in groups:
            address = f'{name}{group[0]["row"]}:{name}{group[-1]["row"]}'
            values = [[item['value']] for item in group]
            sheet.call('PUT', '/values', {'valueRange': {'range': sheet.sid+'!'+address, 'values': values}})
            assert sheet.read(address) == values, 'Annotation readback mismatch'
    changed = {(x['row']-1, x['column']) for x in changes}
    after = sheet.read(f'A1:BZ{last}')
    for r, row in enumerate(live):
        for c, value in enumerate(row):
            if (r, c) not in changed:
                assert after[r][c] == value, f'Unexpected change at {r+1},{c+1}'
    return len(changes)


if __name__ == '__main__':
    parser = arguments(__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    rows = json.loads((ROOT/'work/current_sheet.json').read_text())
    plan = json.loads((ROOT/'work/quarterly_estimate_plan.json').read_text())
    forecasts = json.loads((ROOT/'work/forecast/validated.json').read_text())
    changes, reasons = annotations(rows, plan, load_profit_rows(), forecasts)
    (ROOT/'work/quarterly_annotation_plan.json').write_text(json.dumps(changes, ensure_ascii=False, indent=2))
    print(json.dumps({'changed_cells': len(changes), 'reasons': reasons}, ensure_ascii=False, indent=2), flush=True)
    if args.apply:
        print('Written and verified:', apply(Sheet(args.env_file), rows, changes))
