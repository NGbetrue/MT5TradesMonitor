import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTime
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from monitor.overview import ACCOUNT, LEVEL, LOSS_LIMIT, PNL, STATE, UPDATED, OverviewPage
from monitor.presentation import format_time, mask_login
from monitor.schedule import MonitorSchedule


def _account(key, **changes):
    row = dict(id=key, name="美分" if key == "A" else "美元", login="123456781" if key == "A" else "123456782",
               currency="USC" if key == "A" else "USD", pnl_usd="-12.02", loss="12.02", profit="-1202" if key == "A" else "-12.02",
               threshold="50.00", last_ok=1_700_000_000, health="ok", enabled=True, breached=False, detail="", target_ids=[],
               margin_state="waiting", margin_threshold=None, margin_level=None, margin_last_ok=None, margin_breached=False)
    row.update(changes)
    return row


class OverviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def page(self):
        self.actions = {key: Mock() for key in ("add", "probe", "test", "remove", "route", "threshold", "margin_threshold", "enabled", "qq_test", "rename", "schedule")}
        page = OverviewPage(None, self.actions)
        page.resize(958, 620)
        page.show()
        self.app.processEvents()
        self.addCleanup(self.dispose_page, page)
        return page

    def dispose_page(self, page):
        page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def test_empty_live_instructions_no_default_recipient_or_test_account(self):
        page = self.page()
        self.assertIsNone(page.selected_id())
        self.assertTrue(page.empty.isVisible())
        self.assertFalse(page.table.isVisible())
        self.assertIn("先在本机登录 MT5", page.empty.text())
        self.assertIn("不用填写 MT5 密码", page.empty.toolTip())
        self.assertEqual(page.add_button.text(), "重新识别本机 MT5")
        self.assertTrue(all(not button.isEnabled() for button in page.selected_buttons))
        page.add_button.click()
        self.actions["add"].assert_called_once_with()
        self.assertFalse(page.qq_test_button.isEnabled())

    def test_schedule_draft_crosses_midnight_applies_only_on_confirm_and_compact_controls_fit(self):
        page = self.page()
        page.resize(650, 495)
        self.app.processEvents()
        self.assertIn('全天', page.schedule_summary.text())
        self.assertIn('时段内', page.schedule_status.text())
        for control in (page.schedule_summary, page.schedule_button, page.schedule_status):
            self.assertTrue(control.visibleRegion().contains(control.rect()))
        page.schedule_button.click()
        dialog = page.schedule_dialog
        self.assertFalse(dialog.start.isEnabled() or dialog.end.isEnabled())
        dialog.mode.setCurrentIndex(dialog.mode.findData('daily'))
        dialog.start.setTime(QTime(22, 30))
        dialog.end.setTime(QTime(22, 30))
        dialog.apply_button.click()
        self.assertIn('全天', dialog.error.text())
        self.assertTrue(dialog.isVisible())
        dialog.end.setTime(QTime(6, 15))
        page.refresh([_account('A')], [])
        self.assertEqual(dialog.end.time(), QTime(6, 15))
        self.assertIn('次日 06:15', dialog.hint.text())
        self.actions['schedule'].assert_not_called()
        self.actions['schedule'].side_effect = lambda value: page.refresh([_account('A')], [], schedule=value, active=False)
        dialog.apply_button.click()
        self.actions['schedule'].assert_called_once_with(MonitorSchedule('daily', '22:30', '06:15'))
        self.assertIsNone(page.schedule_dialog)
        self.assertIn('22:30 至 次日 06:15', page.schedule_summary.text())
        self.assertIn('时段外', page.schedule_status.text())
        page.schedule_button.click()
        page.schedule_dialog.mode.setCurrentIndex(0)
        page.schedule_dialog.reject()
        self.assertEqual(self.actions['schedule'].call_count, 1)
        self.assertIn('次日', page.schedule_summary.text())

    def test_pause_marks_both_accounts_old_without_interrupting_editor_or_manual_actions(self):
        page = self.page()
        rows = [_account('A', breached=True, margin_state='ok', margin_level='122.00'),
                _account('B', health='mismatch', detail='原身份不符')]
        page.refresh(rows, [])
        editor = page._controls['A'][0]
        editor.setFocus()
        editor.selectAll()
        QTest.keyClicks(editor, '190')
        page.refresh(rows, [], schedule=MonitorSchedule('daily', '11:00', '12:00'), active=False)
        self.assertIs(editor, page._controls['A'][0])
        self.assertEqual(editor.text(), '190')
        self.assertEqual(page.selected_id(), 'A')
        self.assertEqual({key: label.text() for key, label in page.count_labels.items()}, {'all': '2', 'breach': '1', 'offline': '0'})
        for key, previous in (('A', '上次浮亏触线'), ('B', '上次身份不符')):
            row = page._ids.index(key)
            self.assertIn('时段外·已暂停', page.table.item(row, STATE).text())
            self.assertIn(previous, page.table.item(row, STATE).text())
            self.assertIn('上次有效值', page.table.item(row, PNL).text())
            self.assertEqual(page.table.item(row, UPDATED).toolTip(), format_time(1_700_000_000))
        self.assertIn('旧值', page.table.item(page._ids.index('A'), LEVEL).text())
        self.assertTrue(all(button.isEnabled() for button in page.selected_buttons))
        self.actions['threshold'].assert_not_called()

    def test_card_counts_masking_and_explicit_stale_values_when_disconnected(self):
        page = self.page()
        page.refresh([_account("A"), _account("B", breached=True, loss="51.20", pnl_usd="-51.20", health="offline", detail="终端断开")], [])
        self.assertEqual({key: value.text() for key, value in page.count_labels.items()}, {"all": "2", "breach": "1", "offline": "1"})
        self.assertEqual(page.selected_id(), "B")
        self.assertEqual(page.table.item(0, PNL).text(), "-51.20\n上次有效值")
        self.assertIn("数据中断", page.table.item(0, STATE).text())
        self.assertFalse(page.detail.isVisible())
        page.detail_toggle.click()
        self.assertTrue(page.detail.isVisible())
        self.assertIn("终端断开", page.detail.text())
        self.assertIn("上次已超线", page.detail.text())
        self.assertIn(format_time(1_700_000_000), page.detail.text())
        self.assertIn(mask_login("123456782"), page.table.item(0, 0).text())
        self.assertNotIn("123456782", page.table.item(0, 0).text() + page.detail.text())

    def test_discovery_status_stays_visible_without_accounts_and_does_not_mark_readings_current(self):
        page = self.page()
        for message in ("未发现本机 MT5", "发现多份终端，请核对", "识别失败：访问被拒绝", "已识别，稍后重试"):
            page.set_discovery_status(message)
            page.refresh([], [])
            self.assertTrue(page.discovery_label.isVisible())
            self.assertEqual(page.discovery_label.text(), message)
            self.assertEqual(page.count_labels["all"].text(), "0")

    def test_edit_name_bound_to_account_at_open_even_if_risk_sort_changes(self):
        page = self.page()
        rows = [_account("A"), _account("B")]
        page.refresh(rows, [])

        def edit(*args, **kwargs):
            rows[1]["breached"] = True
            page.refresh(rows, [])
            return "甲的账户", True

        with patch("monitor.overview.QInputDialog.getText", side_effect=edit):
            page.table.cellDoubleClicked.emit(0, ACCOUNT)
        self.actions["rename"].assert_called_once_with("A", "甲的账户")
        with patch("monitor.overview.QInputDialog.getText", return_value=("其他备注", False)):
            page.table.cellDoubleClicked.emit(0, ACCOUNT)
        self.actions["rename"].assert_called_once()

    def test_unknown_currency_not_counted_as_current_usd_or_as_offline_and_missing_never_zero(self):
        page = self.page()
        page.refresh([_account("A", currency="EUR", health="unsupported", loss="12.02", detail="不支持 EUR")], [])
        self.assertEqual(page.table.item(0, 1).text(), "EUR")
        self.assertIn("上次有效值", page.table.item(0, 2).text())
        self.assertIn("金额暂停", page.table.item(0, STATE).text())
        self.assertIn("当前没有有效美元读数", page.detail.text())
        self.assertEqual(page.count_labels["offline"].text(), "0")
        page.refresh([_account("A", currency="", loss=None, last_ok=None, health="waiting")], [])
        self.assertEqual(page.table.item(0, 2).text(), "—")
        self.assertEqual(page.table.item(0, UPDATED).text(), "尚无读数")

    def test_signed_verified_pnl_is_not_the_nonnegative_risk_amount(self):
        page = self.page()
        self.assertIn("净浮动盈亏", page.table.horizontalHeaderItem(PNL).text())
        self.assertIn("美元", page.table.horizontalHeaderItem(PNL).text())
        self.assertIn("浮亏上限", page.table.horizontalHeaderItem(LOSS_LIMIT).text())
        self.assertIn("盈亏", page.table.horizontalHeaderItem(UPDATED).text())
        for raw, pnl, expected, loss in (("5120", "51.20", "+51.20", "0.00"), ("-5120", "-51.20", "-51.20", "51.20"),
                                         ("0", "0.00", "0.00", "0.00")):
            with self.subTest(raw=raw):
                page.refresh([_account("A", currency="USC", profit=raw, pnl_usd=pnl, loss=loss, breached=raw.startswith("-"))], [])
                value = page.table.item(0, PNL)
                self.assertEqual(value.text(), expected)
                self.assertIn(expected + " 美元", value.toolTip())
                self.assertIn(expected + " 美元", page.detail.text())
                self.assertEqual(page.count_labels["breach"].text(), "1" if raw.startswith("-") else "0")
                self.assertEqual(page._controls["A"][0].text(), "50.00")

    def test_missing_pnl_or_missing_success_time_never_uses_clipped_loss_zero_or_foreign_profit(self):
        page = self.page()
        for health in ("waiting", "offline", "mismatch", "unsupported"):
            with self.subTest(health=health):
                row = _account("A", health=health, currency="EUR", profit="999999", pnl_usd=None, loss="0.00")
                page.refresh([row], [])
                self.assertEqual(page.table.item(0, PNL).text(), "—")
                row.update(pnl_usd="0.00", last_ok=None)
                page.refresh([row], [])
                self.assertEqual(page.table.item(0, PNL).text(), "—")
        for stale in ("mismatch", "unsupported", "offline", "waiting"):
            with self.subTest(stale=stale):
                page.refresh([_account("A", health=stale, currency="EUR", profit="-999999", loss="0.00", pnl_usd="33.25")], [])
                item = page.table.item(0, PNL)
                self.assertEqual(item.text(), "+33.25\n上次有效值")
                self.assertIn("非实时", item.toolTip())
                self.assertNotIn("999999", item.toolTip() + page.detail.text())
                self.assertEqual(page.table.item(0, UPDATED).toolTip(), format_time(1_700_000_000))

    def test_old_snapshot_without_saved_pnl_uses_only_known_currency_not_loss(self):
        page = self.page()
        row = _account("A", health="offline", currency="USC", profit="1234", loss="0.00")
        del row["pnl_usd"]
        page.refresh([row], [])
        self.assertEqual(page.table.item(0, PNL).text(), "+12.34\n上次有效值")
        row.update(currency="CHF", health="unsupported")
        page.refresh([row], [])
        self.assertEqual(page.table.item(0, PNL).text(), "—")

    def test_rounding_current_and_stale_margin_levels_for_grid_details_and_tooltips_only(self):
        page = self.page()
        for state in ("ok", "stale", "invalid"):
            with self.subTest(state=state):
                page.refresh([_account("A", margin_level="9778.16819", margin_state=state,
                                       margin_threshold="9778.16818", margin_breached=False)], [])
                item = page.table.item(0, LEVEL)
                for text in (item.text(), item.toolTip(), page.detail.text()):
                    self.assertIn("9778.17%", text)
                    self.assertNotIn("9778.168", text)
                self.assertEqual("旧值" in item.text(), state != "ok")
                self.assertEqual(page.count_labels["breach"].text(), "0")
        page.refresh([_account("A", margin_state="invalid", margin_level="NaN")], [])
        self.assertEqual(page.table.item(0, LEVEL).text(), "读数无效")
        self.assertNotIn("NaN", page.detail.text())

    def test_percentage_floor_opens_full_precision_without_saving_display_rounding(self):
        page = self.page()
        row = _account("A", margin_state="ok", margin_level="123.45678", margin_threshold="123.456789")
        page.refresh([row], [])
        floor = page._controls["A"][3]
        page.add_button.setFocus()
        self.assertEqual(floor.text(), "123.46")
        floor.setFocus()
        self.assertEqual(floor.text(), "123.456789")
        page.refresh([row], [])
        self.assertEqual(floor.text(), "123.456789")
        page.add_button.setFocus()
        self.assertEqual(floor.text(), "123.46")
        self.actions["margin_threshold"].assert_not_called()
        self.assertEqual(row["margin_threshold"], "123.456789")

    def test_two_metrics_count_once_and_margin_can_trigger_independently(self):
        page = self.page()
        row = _account("A", margin_state="ok", margin_level="9778.16", margin_threshold="9778.16", margin_breached=True)
        page.refresh([_account("B"), row], [])
        self.assertEqual(page.selected_id(), "A")
        self.assertEqual(page.table.item(0, LEVEL).text(), "9778.16%")
        self.assertIn("保证金比触线", page.table.item(0, STATE).text())
        row["breached"] = True
        page.refresh([_account("B"), row], [])
        self.assertEqual(page.count_labels["breach"].text(), "1")
        self.assertEqual(page.table.item(0, STATE).text(), "双项触线")

    def test_margin_unavailable_and_stale_are_never_fresh_percentages(self):
        page = self.page()
        for state, value, display in (("no_margin", None, "无保证金占用"), ("invalid", None, "读数无效"),
                                     ("stale", "120.20", "旧值"), ("waiting", None, "暂无读数")):
            with self.subTest(state=state):
                page.refresh([_account("A", margin_state=state, margin_level=value, margin_last_ok=1_700_000_000)], [])
                self.assertIn(display, page.table.item(0, LEVEL).text())
                self.assertIn(format_time(1_700_000_000), page.table.item(0, LEVEL).toolTip())
                if value is None:
                    self.assertNotIn("0%", page.table.item(0, LEVEL).text())

    def test_floor_is_optional_clear_submits_none_and_does_not_edit_loss_limit(self):
        page = self.page()
        row = _account("A")
        page.refresh([row], [])
        editor = page._controls["A"][3]
        self.assertEqual(editor.text(), "")
        self.assertIn("已勾选的目标", editor.toolTip())

        def save(_key, value):
            row["margin_threshold"] = value
            page.refresh([row], [])

        self.actions["margin_threshold"].side_effect = save
        editor.setFocus()
        QTest.keyClicks(editor, "150")
        page.refresh([row], [])
        self.assertEqual(editor.text(), "150")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.actions["margin_threshold"].assert_called_once_with("A", "150")
        editor.selectAll()
        QTest.keyClick(editor, Qt.Key.Key_Backspace)
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.actions["margin_threshold"].assert_called_with("A", None)
        self.actions["threshold"].assert_not_called()
        self.assertEqual(page._controls["A"][0].text(), "50.00")

    def test_refresh_preserves_current_editor_and_account_selection_through_reordering(self):
        page = self.page()
        rows = [_account("A"), _account("B")]
        page.refresh(rows, [])
        self.assertEqual(page.selected_id(), "A")
        field = page._controls["A"][0]
        field.setFocus()
        field.selectAll()
        QTest.keyClicks(field, "100")
        self.assertTrue(field.isModified())
        rows[1].update(health="mismatch", detail="服务器不符")
        page.refresh(rows, [])
        self.assertIs(field, page._controls["A"][0])
        self.assertEqual(field.text(), "100")
        self.assertEqual(page._ids, ["A", "B"])
        self.assertEqual(page.count_labels["offline"].text(), "1")

        def save(key, value):
            rows[0]["threshold"] = value + ".00"
            page.refresh(rows, [])

        self.actions["threshold"].side_effect = save
        QTest.keyClick(field, Qt.Key.Key_Return)
        self.actions["threshold"].assert_called_once_with("A", "100")
        self.assertEqual(page._ids, ["B", "A"])
        self.assertEqual(page.selected_id(), "A")
        self.assertEqual(page._controls["A"][0].text(), "100.00")

    def test_local_rediscovery_does_not_lose_or_reassign_a_threshold_being_typed(self):
        page = self.page()
        first, edited = _account("A"), _account("B")
        page.refresh([first, edited], [])
        floor = page._controls["B"][3]
        floor.setFocus()
        QTest.keyClicks(floor, "223.75")
        fresh = _account("C", health="offline")
        page.refresh([first, edited, fresh], [])
        self.assertEqual(page.count_labels["all"].text(), "3")
        page.refresh([edited, fresh], [])
        self.assertIs(page._controls["B"][3], floor)
        self.assertEqual(floor.text(), "223.75")
        self.assertEqual(page.selected_id(), "B")
        self.actions["margin_threshold"].assert_not_called()
        QTest.keyClick(floor, Qt.Key.Key_Return)
        self.actions["margin_threshold"].assert_called_once_with("B", "223.75")

    def test_target_and_enabled_are_account_specific_and_selection_survives_risk_sort(self):
        page = self.page()
        targets = [dict(id="m", name="授权邮箱", kind="smtp")]
        rows = [_account("A"), _account("B", target_ids=["m"])]
        page.refresh(rows, targets)
        route = page._controls["B"][2]
        self.assertEqual(page._controls["A"][2].text(), "未分配")
        self.assertEqual(route.text(), "已选 1")
        self.assertIn("授权邮箱", route.toolTip())
        route.click()
        self.actions["route"].assert_called_once_with("B")
        self.assertEqual(page.selected_id(), "B")
        page._controls["A"][1].click()
        self.actions["enabled"].assert_called_once_with("A", False)
        self.assertEqual(page.selected_id(), "A")
        rows[1]["breached"] = True
        page.refresh(rows, targets)
        self.assertEqual((page.selected_id(), page.table.currentRow()), ("A", 1))
        for button, operation in zip(page.selected_buttons, ("probe", "test", "remove")):
            button.click()
            self.actions[operation].assert_called_once_with("A")

    def test_active_test_requires_current_account_group_and_updates_on_revocation(self):
        page = self.page()
        targets = [dict(id="g", kind="qq", name="授权群"), dict(id="m", kind="smtp", name="专项邮箱")]
        accounts = [_account("A", target_ids=["m"]), _account("B", target_ids=["g"])]
        page.refresh(accounts, targets)
        self.assertEqual(page.qq_test_button.text(), "测试主动告警")
        self.assertFalse(page.qq_test_button.isEnabled())
        self.assertIn("未绑定 QQ 群", page.detail.text())
        page.qq_test_button.click()
        self.actions["qq_test"].assert_not_called()
        page.table.setCurrentCell(1, 0)
        self.assertTrue(page.qq_test_button.isEnabled())
        self.assertIn("授权群", page.detail.text())
        self.assertNotIn("专项邮箱", page.detail.text())
        self.assertIn("QQ 群 1", page._controls["B"][2].text())
        page.qq_test_button.click()
        self.actions["qq_test"].assert_called_once_with("B")
        page.refresh(accounts, [targets[0]])
        self.assertIn("授权群", page.detail.text())
        page.refresh(accounts, [targets[1]])
        self.assertFalse(page.qq_test_button.isEnabled())
        page.qq_test_button.click()
        self.actions["qq_test"].assert_called_once_with("B")
