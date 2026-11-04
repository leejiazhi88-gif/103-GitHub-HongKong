"""Estimate future quarterly profit from validated annual consensus and seasonality."""
import datetime
import glob
import json
import math
import statistics
from pathlib import Path

from feishu_client import Sheet, arguments

ROOT = Path(__file__).resolve().parents[1]
AS_OF = datetime.date(2026, 10, 29)
QUARTER_COLUMNS = {2026: {3: 36, 4: 37}, 2027: {1: 38, 2: 39, 3: 40, 4: 41},
                   2028: {1: 42, 2: 43, 3: 44, 4: 45}}


def column_name(number):
    result = ''
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def load_profit_rows():
    records = []
    for path in glob.glob(str(ROOT / 'work/data/profit_[0-9]*.json')):
        payload = json.loads(Path(path).read_text())
        records.extend(payload.get('result', {}).get('data', []))
    return records


def preferred_record(records, report_date, report_type):
    matches = [record for record in records
               if record.get('REPORT_DATE', '')[:10] == report_date
               and record.get('REPORT_TYPE') == report_type
               and record.get('AMOUNT') is not None]
    return max(matches, key=lambda record: record.get('ACCOUNT_STANDARD', '')) if matches else None


def annual_quarters(records, year):
    start = f'{year}-01-01'
    endpoints = [(f'{year}-03-31', '一季报'), (f'{year}-06-30', '中报'),
                 (f'{year}-09-30', '三季报'), (f'{year}-12-31', '年报')]
    cumulative = []
    for date, report_type in endpoints:
        record = preferred_record(records, date, report_type)
        if not record or record.get('START_DATE', '')[:10] != start:
            return None
        if cumulative and (record.get('CURRENCY_CODE') != cumulative[0].get('CURRENCY_CODE')
                           or record.get('ACCOUNT_STANDARD') != cumulative[0].get('ACCOUNT_STANDARD')
                           or record.get('ORG_TYPE') != cumulative[0].get('ORG_TYPE')):
            return None
        cumulative.append(record)
    profits = [cumulative[0]['AMOUNT']]
    profits.extend(cumulative[i]['AMOUNT'] - cumulative[i - 1]['AMOUNT'] for i in range(1, 4))
    annual = cumulative[-1]['AMOUNT']
    if annual <= 0 or any(value < 0 for value in profits):
        return None
    if not math.isclose(sum(profits), annual, rel_tol=0.000001, abs_tol=1):
        return None
    return {'quarters': profits, 'annual': annual, 'currency': cumulative[0]['CURRENCY_CODE'],
            'standard': cumulative[0].get('ACCOUNT_STANDARD'), 'org_type': cumulative[0].get('ORG_TYPE')}


def seasonality(records_by_year):
    if not all(year in records_by_year for year in (2024, 2025)):
        return None
    profiles = [records_by_year[year] for year in (2024, 2025)]
    if any(not profile for profile in profiles):
        return None
    if any(profiles[0].get(key) != profiles[1].get(key)
           for key in ('currency', 'standard', 'org_type')):
        return None
    weights = [[value / profile['annual'] for value in profile['quarters']] for profile in profiles]
    if any(abs(weights[0][i] - weights[1][i]) > 0.18 for i in range(4)):
        return None
    return [statistics.mean((weights[0][i], weights[1][i])) for i in range(4)]


def annual_forecast(record, rates):
    if not record or not record.get('usable'):
        return None
    currency = record.get('currency')
    if currency not in rates or not record.get('profit_million_original'):
        return None
    # Convert source million units to CNY 100-million units.
    return record['profit_million_original'] * rates['CNY'] / rates[currency] / 100


def cumulative_actual(records, year, currency_rates, standard=None, org_type=None):
    expected_start = f'{year}-01-01'
    candidates = [record for record in records
                  if record.get('START_DATE', '')[:10] == expected_start
                  and record.get('FISCAL_YEAR') == '12-31'
                  and record.get('REPORT_DATE', '')[:10] <= AS_OF.isoformat()
                  and record.get('REPORT_DATE', '')[:4] == str(year)
                  and record.get('REPORT_DATE', '')[5:10] in ('03-31', '06-30', '09-30')
                  and (standard is None or record.get('ACCOUNT_STANDARD') == standard)
                  and (org_type is None or record.get('ORG_TYPE') == org_type)
                  and record.get('AMOUNT') is not None]
    if not candidates:
        return None
    max_date = max(record['REPORT_DATE'][:10] for record in candidates)
    candidates = [record for record in candidates if record['REPORT_DATE'][:10] == max_date]
    candidates.sort(key=lambda record: (record.get('ACCOUNT_STANDARD', ''), record.get('ORG_TYPE', '')))
    record = candidates[-1]
    currency = record.get('CURRENCY_CODE')
    if currency not in currency_rates:
        return None
    amount_cny_100m = record['AMOUNT'] / currency_rates[currency] * currency_rates['CNY'] / 1e8
    return {'date': max_date, 'amount_cny_100m': amount_cny_100m, 'currency': currency,
            'standard': record.get('ACCOUNT_STANDARD'), 'org_type': record.get('ORG_TYPE')}


def build_plan(rows, profit_rows, forecasts, rates):
    if not rows:
        raise ValueError('Current sheet snapshot is empty')
    by_code = {}
    for record in profit_rows:
        code = str(record.get('SECURITY_CODE', '')).zfill(5)
        if code:
            by_code.setdefault(code, []).append(record)
    forecast_by_code_year = {}
    for record in forecasts:
        forecast_by_code_year[(str(record.get('code', '')).zfill(5), int(record['year']))] = record

    plan = {'updates': [], 'summary': {'companies': 0, 'estimated_companies': 0, 'estimated_cells': 0,
                                      'estimated_2026_q3': 0, 'estimated_2026_q4': 0,
                                      'estimated_2027_2028': 0, 'no_estimate': 0}}
    for row_index, row in enumerate(rows[1:], 2):
        if len(row) < 78 or not isinstance(row[3], str) or not row[3].endswith('.HK'):
            continue
        code = row[3][:5]
        if row[54] != '12-31':
            continue
        plan['summary']['companies'] += 1
        records = by_code.get(code, [])
        selected_series = {}
        for year in (2024, 2025):
            options = []
            series_keys = {(item.get('ACCOUNT_STANDARD'), item.get('CURRENCY_CODE'), item.get('ORG_TYPE'))
                           for item in records if item.get('FISCAL_YEAR') == '12-31'}
            for standard, currency, org_type in series_keys:
                subset = [item for item in records if (item.get('ACCOUNT_STANDARD'),
                          item.get('CURRENCY_CODE'), item.get('ORG_TYPE')) == (standard, currency, org_type)
                          and item.get('FISCAL_YEAR') == '12-31']
                profile = annual_quarters(subset, year)
                if profile:
                    options.append(profile)
            selected_series[year] = max(options, key=lambda p: p['standard'] or '') if options else None
        weights = seasonality(selected_series)
        if weights is None:
            plan['summary']['no_estimate'] += 1
            continue

        row_updates = []
        notes = []
        for year in (2027, 2028):
            annual_cny = annual_forecast(forecast_by_code_year.get((code, year)), rates)
            if annual_cny is None or annual_cny <= 0:
                continue
            for quarter, column in QUARTER_COLUMNS[year].items():
                if isinstance(row[column], (int, float)):
                    continue
                value = round(annual_cny * weights[quarter - 1], 2)
                row_updates.append({'row': row_index, 'column': column, 'value': value,
                                    'year': year, 'quarter': quarter,
                                    'reason': f'FY{year}年度综合预测×2024/2025历史Q{quarter}占比'})
                notes.append(f'{year}Q{quarter}按FY{year}经济通年度综合纯利×2024/2025同季历史占比分配')

        profile_2025 = selected_series[2025]
        actual_2026 = cumulative_actual(records, 2026, rates,
                                        profile_2025['standard'], profile_2025['org_type'])
        annual_2026 = annual_forecast(forecast_by_code_year.get((code, 2026)), rates)
        if (actual_2026 and actual_2026['date'].endswith(('06-30', '09-30')) and annual_2026
                and annual_2026 > actual_2026['amount_cny_100m']):
            remainder = annual_2026 - actual_2026['amount_cny_100m']
            first_future_quarter = 3 if actual_2026['date'].endswith('06-30') else 4
            quarter_weights = weights[first_future_quarter - 1:]
            total_weight = sum(quarter_weights)
            if total_weight > 0:
                for quarter in range(first_future_quarter, 5):
                    column = QUARTER_COLUMNS[2026][quarter]
                    if isinstance(row[column], (int, float)):
                        continue
                    value = round(remainder * weights[quarter - 1] / total_weight, 2)
                    row_updates.append({'row': row_index, 'column': column, 'value': value,
                                        'year': 2026, 'quarter': quarter,
                                        'reason': f'FY2026年度综合预测扣除{actual_2026["date"]}累计实际后按历史季节性分配'})
                    notes.append(f'2026Q{quarter}用FY2026经济通年度综合纯利扣除{actual_2026["date"]}累计实际后按历史季节性分配')

        if row_updates:
            plan['updates'].extend(row_updates)
            if '估算备注：' not in str(row[72] or ''):
                note = ('估算备注：' + '；'.join(notes)
                        + '。历史季节性取2024及2025完整季度净利润占全年比例的均值，仅用于季度拆分；不是券商单季一致预期。源表利润币种按2026-10-29汇率统一为人民币亿元。估算值红字；来源利润口径/历史可比性未逐份核对。')
                plan['updates'].append({'row': row_index, 'column': 72,
                                        'value': str(row[72] or '').strip() + ('；' if row[72] else '') + note,
                                        'note': True})
            plan['summary']['estimated_companies'] += 1
            plan['summary']['estimated_cells'] += len(row_updates)
            plan['summary']['estimated_2026_q3'] += sum(v['year'] == 2026 and v['quarter'] == 3 for v in row_updates)
            plan['summary']['estimated_2026_q4'] += sum(v['year'] == 2026 and v['quarter'] == 4 for v in row_updates)
            plan['summary']['estimated_2027_2028'] += sum(v['year'] in (2027, 2028) for v in row_updates)
        else:
            plan['summary']['no_estimate'] += 1
    plan['summary']['no_estimate'] = plan['summary']['companies'] - plan['summary']['estimated_companies']
    for item in plan['updates']:
        item['before'] = rows[item['row'] - 1][item['column']]
        item['code'] = rows[item['row'] - 1][3]
    return plan


def apply_plan(sheet, plan):
    if not plan['updates']:
        return {'written_cells': 0, 'notes': 0}
    last = max(item['row'] for item in plan['updates'])
    live = sheet.read(f'A1:BZ{last}')
    for item in plan['updates']:
        row = live[item['row'] - 1]
        if item.get('code') and row[3] != item['code']:
            raise RuntimeError('Online company order changed; regenerate the plan')
        if row[item['column']] not in (item.get('before', item['value']), item['value']):
            raise RuntimeError('Online target changed; inspect before applying the plan')
    cell_updates = [item for item in plan['updates'] if not item.get('note')]
    notes = [item for item in plan['updates'] if item.get('note')]
    ranges = []
    by_row = {}
    for item in cell_updates:
        by_row.setdefault(item['row'], {})[item['column']] = item['value']
    for row_number, cells in by_row.items():
        columns = sorted(cells)
        block_start = previous = columns[0]
        for column in columns[1:] + [None]:
            if column is not None and column == previous + 1:
                previous = column
                continue
            start_name = column_name(block_start + 1)
            end_name = column_name(previous + 1)
            values = [[cells[index] for index in range(block_start, previous + 1)]]
            sheet.call('PUT', '/values', {'valueRange': {
                'range': f'{sheet.sid}!{start_name}{row_number}:{end_name}{row_number}',
                'values': values}})
            if column is not None:
                block_start = previous = column
    for item in notes:
        address = f'{sheet.sid}!BU{item["row"]}:BU{item["row"]}'
        sheet.call('PUT', '/values', {'valueRange': {'range': address, 'values': [[item['value']] ]}})
    for item in cell_updates:
        col = column_name(item['column'] + 1)
        ranges.append(f'{sheet.sid}!{col}{item["row"]}:{col}{item["row"]}')
    if ranges:
        for start in range(0, len(ranges), 200):
            sheet.call('PUT', '/styles_batch_update', {'data': [{
                'ranges': ranges[start:start + 200], 'style': {'foreColor': '#C00000'}}]})
    target_rows = sorted({item['row'] for item in plan['updates']})
    for start in range(0, len(target_rows), 50):
        chunk = target_rows[start:start + 50]
        first, last = chunk[0], chunk[-1]
        quarterly = sheet.read(f'AK{first}:AT{last}')
        note_values = sheet.read(f'BU{first}:BU{last}')
        for item in plan['updates']:
            if item['row'] not in chunk:
                continue
            offset = item['row'] - first
            if item.get('note'):
                actual = note_values[offset][0] if offset < len(note_values) and note_values[offset] else None
                if actual != item['value']:
                    raise AssertionError(f'Note verification failed at BU{item["row"]}')
            else:
                actual_row = quarterly[offset] if offset < len(quarterly) else []
                column_offset = item['column'] - 36
                actual = actual_row[column_offset] if column_offset < len(actual_row) else None
                if not math.isclose(float(str(actual).replace(',', '')), item['value'], rel_tol=1e-9, abs_tol=0.01):
                    raise AssertionError(f'Value verification failed at row {item["row"]}, column {item["column"]}: {actual!r}')
    return {'written_cells': len(cell_updates), 'notes': len(notes)}


if __name__ == '__main__':
    parser = arguments(__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--resume-plan', action='store_true', help='Use the previously saved write plan')
    args = parser.parse_args()
    plan_path = ROOT / 'work/quarterly_estimate_plan.json'
    if args.resume_plan:
        plan = json.loads(plan_path.read_text())
    else:
        rows = json.loads((ROOT / 'work/current_sheet.json').read_text())
        profits = load_profit_rows()
        forecasts = json.loads((ROOT / 'work/forecast/validated.json').read_text())
        rates = json.loads((ROOT / 'work/fx.json').read_text())['rates']
        plan = build_plan(rows, profits, forecasts, rates)
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2))
    print(json.dumps(plan['summary'], ensure_ascii=False, indent=2))
    if args.apply:
        sheet = Sheet(args.env_file)
        print(json.dumps(apply_plan(sheet, plan), ensure_ascii=False))
