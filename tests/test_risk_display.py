import unittest
from unittest.mock import patch

from monitor.machine import machine_name
from monitor.presentation import format_percent, format_usd_profit, margin_preview, signed_usd_profit


class RiskDisplayTests(unittest.TestCase):
    def test_uses_the_local_machine_not_an_address_or_login(self):
        with patch('monitor.machine.socket.gethostname', return_value='VPS-01.internal.test'):
            self.assertEqual(machine_name(), 'VPS-01')
        with (patch('monitor.machine.socket.gethostname', side_effect=OSError),
              patch.dict('os.environ', {'COMPUTERNAME': 'VPS-02'})):
            self.assertEqual(machine_name(), 'VPS-02')
        for invalid in ('192.0.2.1', '2001:db8::4', 'someone@corp', 'VPS\nsecret'):
            with (self.subTest(invalid=invalid), patch('monitor.machine.socket.gethostname', return_value=invalid),
                  patch.dict('os.environ', {'COMPUTERNAME': ''})):
                self.assertEqual(machine_name(), '未知主机')

    def test_signed_display_and_connection_preview_round_without_negative_zero(self):
        for code, raw, display in [('USC', '5120', '+51.20'), ('USD', '-51.205', '-51.21'),
                                   ('USD', '-0.004', '0.00'), ('USD', 0, '0.00'), ('EUR', 100, '—')]:
            self.assertEqual(signed_usd_profit(code, raw), display)
        self.assertEqual(format_usd_profit('1e-342'), '0.00')
        self.assertEqual(margin_preview({'margin': '5', 'margin_level': '9778.155'}), '9778.16%')
        self.assertEqual(format_percent('150'), '150.00%')
        self.assertEqual(format_percent('nan'), '—')
        self.assertIn('无保证金占用', margin_preview({'margin': 0, 'margin_level': 0}))
