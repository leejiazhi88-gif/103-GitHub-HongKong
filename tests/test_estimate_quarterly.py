import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from estimate_quarterly import annual_forecast, annual_quarters, seasonality, build_plan


def cumulative(year, amounts, currency='CNY'):
    dates = ('03-31', '06-30', '09-30', '12-31')
    kinds = ('一季报', '中报', '三季报', '年报')
    return [{'START_DATE': f'{year}-01-01', 'REPORT_DATE': f'{year}-{date}',
             'FISCAL_YEAR': '12-31', 'REPORT_TYPE': kind, 'AMOUNT': amount,
             'CURRENCY_CODE': currency, 'ACCOUNT_STANDARD': 'IFRS', 'ORG_TYPE': '004'}
            for date, kind, amount in zip(dates, kinds, amounts)]


class QuarterlyEstimateTests(unittest.TestCase):
    def test_standalone_quarters_are_differences_of_cumulative_reports(self):
        profile = annual_quarters(cumulative(2025, [10, 25, 50, 100]), 2025)
        self.assertEqual(profile['quarters'], [10, 15, 25, 50])
        self.assertEqual(sum(profile['quarters']), profile['annual'])

    def test_incomplete_or_loss_quarter_history_is_rejected(self):
        self.assertIsNone(annual_quarters(cumulative(2025, [10, 25, 50],), 2025))
        self.assertIsNone(annual_quarters(cumulative(2025, [10, 25, 5, 100]), 2025))

    def test_unstable_seasonality_is_rejected(self):
        first = {'quarters': [25, 25, 25, 25], 'annual': 100}
        second = {'quarters': [5, 30, 30, 35], 'annual': 100}
        self.assertIsNone(seasonality({2024: first, 2025: second}))

    def test_forecast_converts_million_original_to_cny_hundred_million(self):
        record = {'usable': True, 'currency': 'HKD', 'profit_million_original': 1000}
        self.assertAlmostEqual(annual_forecast(record, {'CNY': 6.7, 'HKD': 7.8}),
                               1000 * 6.7 / 7.8 / 100, places=4)

    def fixture(self, fiscal='12-31'):
        row = ['missing'] * 78
        row[3], row[54] = '00001.HK', fiscal
        records = cumulative(2024, [10e8, 30e8, 60e8, 100e8])
        records += cumulative(2025, [10e8, 30e8, 60e8, 100e8])
        records += cumulative(2026, [12e8, 35e8, 70e8])
        for record in records:
            record['SECURITY_CODE'] = '00001'
        forecasts = [{'code': '00001', 'year': str(y), 'usable': True,
                      'currency': 'CNY', 'profit_million_original': 12000}
                     for y in (2026, 2027, 2028)]
        return row, records, forecasts

    def test_q4_is_annual_less_ytd_actual_and_published_q3_survives(self):
        row, records, forecasts = self.fixture()
        row[36] = 35
        plan = build_plan([['header'], row], records, forecasts, {'CNY': 6.7})
        cells = {x['column']: x['value'] for x in plan['updates'] if not x.get('note')}
        self.assertNotIn(36, cells)
        self.assertEqual(cells[37], 50)
        self.assertEqual([cells[i] for i in range(38, 42)], [12, 24, 36, 48])
        self.assertEqual(sum(cells[i] for i in range(38, 42)), 120)

    def test_remaining_half_uses_normalized_seasonality(self):
        row, records, forecasts = self.fixture()
        records = [r for r in records if r['REPORT_DATE'] != '2026-09-30']
        plan = build_plan([['header'], row], records, forecasts, {'CNY': 6.7})
        cells = {x['column']: x['value'] for x in plan['updates'] if not x.get('note')}
        self.assertAlmostEqual(cells[36], 85 * 3 / 7, places=2)
        self.assertAlmostEqual(cells[37], 85 * 4 / 7, places=2)
        self.assertAlmostEqual(cells[36] + cells[37] + 35, 120, places=2)

    def test_non_calendar_fiscal_year_does_not_map_to_calendar_quarters(self):
        row, records, forecasts = self.fixture('03-31')
        self.assertEqual(build_plan([['header'], row], records, forecasts, {'CNY': 6.7})['updates'], [])

    def test_mismatched_history_currency_is_rejected(self):
        first = annual_quarters(cumulative(2024, [10, 30, 60, 100], 'CNY'), 2024)
        second = annual_quarters(cumulative(2025, [10, 30, 60, 100], 'USD'), 2025)
        self.assertIsNone(seasonality({2024: first, 2025: second}))


if __name__ == '__main__':
    unittest.main()
