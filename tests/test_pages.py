import os
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPlainTextEdit, QPushButton, QWidget

from monitor.cooldown import CooldownPolicy
from monitor.pages import HistoryPage, SettingsPage
from monitor.windows import AutostartError


class PagesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.host = QWidget()
        self.add = Mock()
        self.test_target = Mock()
        self.remove = Mock()
        self.read_reg = self.enterContext(patch("monitor.pages.windows.autostart_enabled", return_value=False))
        self.write_reg = self.enterContext(patch("monitor.pages.windows.set_autostart"))
        self.targets = [{"id": "aa", "name": "本人授权的群", "kind": "feishu"},
                        {"id": "bb", "name": "本人授权的邮箱", "kind": "smtp"}]

    def tearDown(self):
        self.host.close()
        self.host.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def settings(self, **actions):
        return SettingsPage(self.host, self.add, self.test_target, self.remove, **actions)

    @staticmethod
    def row(number, **edits):
        data = dict(time=1700000000 + number, account="账户甲", reason="浮亏达到预警金额", actual="51.20",
                    threshold="50.00", unit="USD", channel="飞书 · 授权群", result="渠道已接受（第 1 次尝试）")
        data.update(edits)
        return data

    def test_empty_history_explains_when_rows_will_appear(self):
        page = HistoryPage(self.host)
        self.assertEqual(page.stack.currentIndex(), 0)
        self.assertTrue(any("尚无提醒记录" in label.text() for label in page.stack.currentWidget().findChildren(QLabel)))
        self.assertEqual(page.table.rowCount(), 0)

    def test_history_caps_200_most_recent_with_every_field_and_complete_reason(self):
        page = HistoryPage(self.host)
        rows = [self.row(index) for index in range(210)]
        reason = "投递结果未知：未收到收件端确认；" + "请先自行核对。" * 20
        rows[-1]["result"] = reason
        page.refresh(rows)
        self.assertEqual(page.stack.currentIndex(), 1)
        self.assertEqual(page.table.rowCount(), 200)
        self.assertIn("更早的未完成任务仍在后台", page.counter.toolTip())
        displayed = [page.table.item(0, column).text() for column in range(7)]
        self.assertEqual(displayed, [datetime.fromtimestamp(rows[-1]["time"]).strftime("%Y-%m-%d %H:%M:%S"),
                                     "账户甲", "浮亏达到预警金额", "51.20 美元", "50.00 美元", "飞书 · 授权群", reason])
        self.assertIn(reason, page.detail.text())
        for column in range(7):
            self.assertIn(reason, page.table.item(0, column).toolTip())
        page.table.cellDoubleClicked.emit(0, 6)
        popup = page.findChild(QDialog)
        self.assertIsNotNone(popup)
        self.assertIn(reason, popup.findChild(QPlainTextEdit).toPlainText())
        self.assertTrue(popup.findChild(QPlainTextEdit).isReadOnly())
        popup.close()

    def test_history_keeps_selected_channel_on_refresh_and_renders_unavailable_amounts(self):
        page = HistoryPage(self.host)
        alpha = self.row(20)
        beta = self.row(20, channel="邮件 · 授权邮箱", actual=None, threshold=None, result="等待发送")
        page.refresh([alpha, beta])
        page.table.selectRow(1)
        self.assertIn("等待发送", page.detail.text())
        beta = dict(beta, result="第 1 次失败：未连接；10 秒后重试")
        page.refresh([self.row(25), alpha, beta])
        self.assertEqual(page.table.currentRow(), 2)
        self.assertIn(beta["result"], page.detail.text())
        self.assertEqual(page.table.item(2, 3).text(), "—")
        self.assertEqual(page.table.item(2, 4).text(), "—")
        page.refresh([])
        self.assertEqual(page.stack.currentIndex(), 0)
        self.assertNotIn("10 秒后重试", page.detail.text())

    def test_separate_metric_units_including_percentage_without_guessing(self):
        page = HistoryPage(self.host)
        page.refresh([self.row(5, unit="%", actual="90.11", threshold="100.00", channel="已授权邮箱"),
                      self.row(4), self.row(3, unit=None, actual=None, threshold=None)])
        self.assertEqual(page.table.horizontalHeaderItem(3).text(), "实际值")
        self.assertEqual([page.table.item(index, 3).text() for index in range(3)], ["90.11%", "51.20 美元", "—"])
        self.assertEqual(page.table.item(0, 4).text(), "100.00%")
        self.assertIn("实际值：90.11%", page._description(0))

    def test_history_displays_rounded_ratio_and_retains_the_event_identity_snapshot(self):
        page = HistoryPage(self.host)
        text = 'MT5 账号：12345678\nMT5 服务器：Broker-Test\n监控 VPS：VPS-01\n保证金比：97.79%'
        page.refresh([self.row(6, unit='%', actual='97.78501', threshold='100.001', message=text)])
        self.assertEqual(page.table.item(0, 3).text(), '97.79%')
        self.assertEqual(page.table.item(0, 4).text(), '100.00%')
        self.assertIn(text, page._description(0))
        page.refresh([self.row(6, unit='%', actual='97.78501', threshold='100.001')])
        self.assertNotIn('VPS-01', page._description(0))

    def test_row_buttons_need_no_prior_selection_and_target_clicked_id_after_reorder(self):
        page = self.settings()
        page.refresh(self.targets)
        self.assertIsNone(page._selected_id())
        self.assertEqual(page.table.item(0, 1).text(), "飞书（已有）")
        self.assertEqual([page.table.horizontalHeaderItem(index).text() for index in range(3)], ["目标名称", "渠道", "操作"])
        test, edit, delete = page.row_actions("bb")
        self.assertEqual([button.text() for button in (test, edit, delete)], ["测试", "编辑", "删除"])
        test.click()
        self.test_target.assert_called_once_with("bb")
        self.assertTrue(page.select_target("aa"))
        delete.click()
        self.remove.assert_called_once_with("bb")
        page.refresh(list(reversed(self.targets)))
        self.assertEqual(page.table.currentRow(), 0)
        self.assertEqual(page.table.item(0, 0).data(Qt.ItemDataRole.UserRole), "bb")
        page.row_actions("aa")[0].click()
        self.test_target.assert_called_with("aa")
        page.refresh([self.targets[0]])
        self.assertIsNone(page.row_actions("bb"))
        self.assertEqual(page._selected_id(), "aa")

    def test_settings_tests_only_selected_qq_without_account(self):
        page = self.settings()
        page.add_qq_button.click()
        self.add.assert_called_once_with("qq")
        page.refresh([dict(id="qq1", kind="qq", name="业务群"), dict(id="hook1", kind="webhook", name="企微")])
        self.assertEqual(page.table.item(0, 1).text(), "QQ 官方机器人")
        test, _, delete = page.row_actions("qq1")
        self.assertTrue(test.isEnabled())
        self.assertEqual(test.text(), "测试")
        self.assertIn("测试主动告警", test.accessibleName())
        self.assertIn("不含账户信息", test.toolTip())
        self.assertIn("仅测试此 QQ 群", test.toolTip())
        self.assertIn("每次点击都尝试发送", test.toolTip())
        self.assertIn("也不占用冷却", test.toolTip())
        test.click()
        self.test_target.assert_called_once_with("qq1")
        delete.click()
        self.remove.assert_called_once_with("qq1")
        page.row_actions("hook1")[0].click()
        self.test_target.assert_called_with("hook1")
        page.refresh([])
        self.assertIsNone(page.row_actions("qq1"))
        self.assertEqual(self.test_target.call_count, 2)

    def test_edit_button_supports_every_known_kind_by_id_even_if_names_collide(self):
        edit = Mock()
        page = self.settings(on_edit=edit)
        targets = [dict(id="old", name="同名目标", kind="feishu"), dict(id="qq", name="同名目标", kind="qq"),
                   dict(id="email", name="同名目标", kind="smtp"), dict(id="hook", name="同名目标", kind="webhook"),
                   dict(id="paid", name="同名目标", kind="spug_xsend"), dict(id="legacy", name="同名目标", kind="spug")]
        page.refresh(targets)
        for target in targets:
            button = page.row_actions(target["id"])[1]
            self.assertTrue(button.isEnabled())
            button.click()
        self.assertEqual([call.args for call in edit.call_args_list], [(target["id"],) for target in targets])
        edit.reset_mock()
        unavailable = dict(id="unknown", name="同名目标", kind="unsupported")
        page.refresh([unavailable])
        self.assertTrue(page.select_target("unknown"))
        test, button, delete = page.row_actions("unknown")
        self.assertFalse(test.isEnabled() or button.isEnabled())
        self.assertTrue(delete.isEnabled())
        test.click()
        button.click()
        page.table.cellDoubleClicked.emit(0, 0)
        QTest.keyClick(page.table, Qt.Key.Key_Return)
        edit.assert_not_called()
        self.test_target.assert_not_called()
        delete.click()
        self.remove.assert_called_once_with("unknown")
        without_editor = self.settings()
        without_editor.refresh(targets)
        self.assertTrue(without_editor.select_target("email"))
        self.assertFalse(without_editor.row_actions("email")[1].isEnabled())

    def test_spug_row_marks_all_direct_modes_chargeable_and_only_allows_reconfigure_for_legacy(self):
        edit = Mock()
        page = self.settings(on_edit=edit)
        page.refresh([dict(id='a', name='值班', kind='qq'), dict(id='z', name='值班', kind='spug_xsend', token='private-fixture'),
                      dict(id='old', name='值班', kind='spug', url='https://push.spug.cc/send/private-fixture')])
        page.select_target('a')
        test, edit_button, delete = page.row_actions('z')
        self.assertEqual(page.table.item(1, 1).text(), 'Spug 直发')
        self.assertEqual((test.text(), edit_button.text(), delete.text()), ('测试', '编辑', '删除'))
        for text in (test.accessibleName(), test.toolTip()):
            self.assertIn('可能计费', text)
            self.assertNotIn('private-fixture', text)
        for text in ('不选语音', '每次确认', '不受本机告警冷却限制，也不占用冷却'):
            self.assertIn(text, test.toolTip())
        test.click()
        self.test_target.assert_called_once_with('z')
        edit_button.click()
        edit.assert_called_once_with('z')
        delete.click()
        self.remove.assert_called_once_with('z')
        self.assertIn('旧模板已停用', page.table.item(2, 1).text())
        blocked, reconfigure, remove = page.row_actions('old')
        self.assertFalse(blocked.isEnabled())
        blocked.click()
        self.assertEqual(self.test_target.call_count, 1)
        self.assertTrue(reconfigure.isEnabled() and remove.isEnabled())
        self.assertIn('重配为 Spug 直发', reconfigure.toolTip())
        reconfigure.click()
        edit.assert_called_with('old')

    def test_double_click_and_enter_edit_once_and_keep_selection_after_reordering(self):
        edit = Mock()
        page = self.settings(on_edit=edit)
        page.resize(510, 388)
        self.host.resize(510, 388)
        self.host.show()
        page.refresh(self.targets)
        self.app.processEvents()
        cell = page.table.visualItemRect(page.table.item(1, 1)).center()
        QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=cell)
        QTest.mouseDClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=cell)
        edit.assert_called_once_with("bb")
        edit.reset_mock()
        page.refresh([dict(self.targets[1], name="新名称"), self.targets[0]])
        page.tabs.setCurrentIndex(1)
        self.assertTrue(page.select_target("bb"))
        self.assertEqual(page.tabs.currentIndex(), 0)
        self.assertTrue(page.table.hasFocus())
        self.assertEqual(page.table.currentRow(), 0)
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            QTest.keyClick(page.table, key)
            edit.assert_called_once_with("bb")
            edit.reset_mock()
        self.assertFalse(page.select_target("removed"))
        self.assertIsNone(page._selected_id())
        QTest.keyClick(page.table, Qt.Key.Key_Return)
        edit.assert_not_called()
        self.test_target.assert_not_called()
        self.remove.assert_not_called()

    def test_small_screen_primary_add_order_and_only_inline_row_buttons(self):
        page = self.settings(on_edit=Mock())
        self.host.resize(482, 333)
        page.resize(self.host.size())
        self.host.show()
        page.refresh(self.targets)
        page.select_target("bb")
        self.app.processEvents()
        adds = page.add_email_button, page.add_qq_button, page.add_spug_button, page.add_webhook_button
        for button in adds:
            self.assertEqual(button.objectName(), "primary")
            button.click()
        self.assertEqual(page.add_spug_button.text(), '新增 Spug 直发')
        self.assertEqual([call.args for call in self.add.call_args_list], [("smtp",), ("qq",), ("spug_xsend",), ("webhook",)])
        centers = [button.mapTo(page, button.rect().center()) for button in adds]
        add_positions = [(point.y(), point.x()) for point in centers]
        self.assertEqual(add_positions, sorted(add_positions))
        self.assertLess(centers[1].y(), centers[2].y())
        for button in (*adds, *page.row_actions("aa"), *page.row_actions("bb")):
            self.assertTrue(button.isEnabled())
            self.assertTrue(button.visibleRegion().contains(button.rect()), button.text())
        tab = page.tabs.widget(0)
        external = [button for button in tab.findChildren(QPushButton) if button.isVisible() and not page.table.isAncestorOf(button)]
        self.assertEqual(set(external), set(adds))
        for row in range(2):
            cell = page.table.cellWidget(row, 2)
            self.assertEqual([cell.layout().itemAt(index).widget().text() for index in range(3)], ["测试", "编辑", "删除"])
        self.assertEqual(page.table.horizontalScrollBar().maximum(), 0)
        self.host.resize(920, 460)
        page.resize(self.host.size())
        self.app.processEvents()
        centers = [button.mapTo(page, button.rect().center()) for button in adds]
        self.assertEqual(len({point.y() for point in centers}), 1)
        self.assertEqual([point.x() for point in centers], sorted(point.x() for point in centers))

    def test_large_list_builds_one_page_only_and_all_ids_can_be_selected_across_boundaries(self):
        edit = Mock()
        page = self.settings(on_edit=edit)
        total = 512
        targets = [dict(id=str(index), name="相同名称", kind=("qq", "smtp")[index % 2]) for index in range(total)]
        page.refresh(targets)
        self.assertEqual(page.target_counter.text(), "共 512 个目标")
        self.assertFalse(page.prev_page.isEnabled())
        seen = []
        while True:
            self.assertLessEqual(page.table.rowCount(), page.PAGE_SIZE)
            self.assertEqual(len(page._row_buttons), page.table.rowCount())
            seen.extend(page._target_at(row) for row in range(page.table.rowCount()))
            if not page.next_page.isEnabled():
                break
            page.next_page.click()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(seen, [target["id"] for target in targets])
        self.assertTrue(page.select_target("32"))
        self.assertEqual(page.table.currentRow(), 0)
        page.row_actions("33")[1].click()
        edit.assert_called_once_with("33")
        self.assertTrue(page.select_target("511"))
        QTest.keyClick(page.table, Qt.Key.Key_Enter)
        self.assertEqual(edit.call_args.args, ("511",))
        self.assertFalse(page.next_page.isEnabled())
        self.assertTrue(page.prev_page.isEnabled())

    def test_after_shrink_reorder_or_offpage_changes_stale_signals_cannot_retarget(self):
        from shiboken6 import isValid

        page = self.settings(on_edit=Mock())
        targets = [dict(id=str(index), name=f"账号组 {index}", kind="smtp") for index in range(page.PAGE_SIZE + 1)]
        page.refresh(targets)
        old = page.row_actions("0")[0]
        targets[-1]["name"] = "页外改名"
        page.refresh(targets)
        self.assertIs(old, page.row_actions("0")[0], "页外数据变化无需重建当前控件")
        page.next_page.click()
        self.assertEqual(page.table.rowCount(), 1)
        if isValid(old):
            old.click()
        self.test_target.assert_not_called()
        page.select_target(str(page.PAGE_SIZE))
        page.refresh(targets[:-1])
        self.assertIsNone(page._selected_id())
        self.assertTrue(page.pager.isHidden())
        page.select_target("0")
        page.refresh(list(reversed(targets)))
        self.assertEqual(page._selected_id(), "0")
        self.assertEqual(page.table.rowCount(), 1)
        self.assertFalse(page.next_page.isEnabled())
        page.refresh([])
        self.assertTrue(page.pager.isHidden())
        self.assertEqual(page.table.rowCount(), 0)
        self.assertIsNone(page.row_actions("0"))

    def test_saving_global_values_handles_empty_percent_and_reentrant_refresh(self):
        commit = Mock()
        page = self.settings(on_defaults=commit)
        commit.side_effect = lambda *_: page.refresh(self.targets, {"threshold": "75.00", "margin_threshold": None})
        page.refresh(self.targets, {"threshold": "30.00", "margin_threshold": "110.00"})
        page.threshold_edit.selectAll()
        QTest.keyClicks(page.threshold_edit, "75")
        page.margin_edit.selectAll()
        QTest.keyClick(page.margin_edit, Qt.Key.Key_Backspace)
        page.refresh(self.targets, {"threshold": "30.00", "margin_threshold": "110.00"})
        self.assertEqual(page.threshold_edit.text(), "75")
        self.assertEqual(page.margin_edit.text(), "")
        page.save_defaults_button.click()
        commit.assert_called_once_with("75", None)
        self.assertEqual(page.threshold_edit.text(), "75.00")
        self.assertIn("首次识别", page.defaults_note.text())
        self.assertFalse(page.restore_defaults_button.isEnabled())

    def test_dirty_values_block_transfer_until_reverted_or_saved_and_update_after_import(self):
        export, transfer_in = Mock(), Mock()
        page = self.settings(on_defaults=Mock(), on_export=export, on_import=transfer_in)
        self.assertEqual((page.export_button.text(), page.import_button.text()), ("导出 JSON", "导入配置"))
        self.assertIn(".mt5cfg", page.import_button.toolTip())
        texts = [widget.text() for widget in page.tabs.widget(1).findChildren(QLabel)]
        self.assertIn("导出文件包含明文凭据，请妥善保管。", texts)
        self.assertFalse(any("口令" in text for text in texts))
        page.refresh([], {"threshold": "99.00", "margin_threshold": None})
        page.threshold_edit.setText("100")
        for button in (page.export_button, page.import_button):
            self.assertFalse(button.isEnabled())
            self.assertIn("先保存", button.toolTip())
            button.click()
        export.assert_not_called()
        transfer_in.assert_not_called()
        page.refresh(self.targets, {"threshold": "149.00", "margin_threshold": "20.00"})
        self.assertEqual((page.threshold_edit.text(), page.margin_edit.text()), ("100", ""))
        self.assertIn("草稿", page.defaults_note.text())
        page.restore_defaults_button.click()
        self.assertEqual((page.threshold_edit.text(), page.margin_edit.text()), ("149.00", "20.00"))
        page.import_button.click()
        transfer_in.assert_called_once_with()
        page.refresh(self.targets, {"threshold": "80.00", "margin_threshold": None})
        self.assertEqual((page.threshold_edit.text(), page.margin_edit.text()), ("80.00", ""))
        page.export_button.click()
        export.assert_called_once_with()

    def test_invalid_and_rejected_defaults_keep_draft_do_not_signal_saved_or_enable_export(self):
        commit = Mock(return_value=False)
        page = self.settings(on_defaults=commit, on_export=Mock())
        page.margin_edit.setText("NaN")
        page.save_defaults_button.click()
        commit.assert_not_called()
        self.assertIn("百分数", page.defaults_note.text())
        page.margin_edit.setText("150.123")
        page.save_defaults_button.click()
        commit.assert_called_once_with("50.00", "150.123")
        self.assertIn("未保存", page.defaults_note.text())
        self.assertEqual(page.margin_edit.text(), "150.123")
        self.assertFalse(page.export_button.isEnabled())

    def test_policy_defaults_validation_and_save_are_independent_of_edited_thresholds(self):
        save, defaults = Mock(), Mock()
        page = self.settings(on_cooldown=save, on_defaults=defaults, on_export=Mock(), on_import=Mock())
        self.assertEqual((page.scope_box.currentData(), page.normal_minutes_edit.text(), page.spug_minutes_edit.text()), ('shared', '5', '30'))
        self.assertIn('所有账号共用', page.scope_box.currentText())
        page.threshold_edit.setText('100')
        page.scope_box.setCurrentIndex(page.scope_box.findData('account'))
        self.assertIn('每个账号独立', page.scope_box.currentText())
        for field in (page.normal_minutes_edit, page.spug_minutes_edit):
            for invalid in ('', '0', '-1', '1441', '5.5', '1e2'):
                with self.subTest(field=field.accessibleName(), invalid=invalid):
                    field.setText(invalid)
                    page.save_cooldown_button.click()
                    self.assertIn('1–1440', page.cooldown_note.text())
                    self.assertEqual(field.text(), invalid)
                    self.assertFalse(page.import_button.isEnabled())
            field.setText('1')
        save.assert_not_called()
        page.spug_minutes_edit.setText('1440')
        page.save_cooldown_button.click()
        save.assert_called_once_with(CooldownPolicy('account', 1, 1440))
        defaults.assert_not_called()
        self.assertEqual(page.threshold_edit.text(), '100')
        self.assertIn('已保存', page.cooldown_note.text())
        self.assertFalse(page.restore_cooldown_button.isEnabled())
        self.assertTrue(page.restore_defaults_button.isEnabled())
        self.assertFalse(page.export_button.isEnabled())
        page.restore_defaults_button.click()
        self.assertTrue(page.export_button.isEnabled())
        self.assertEqual(page.spug_minutes_edit.text(), '1440')

    def test_policy_draft_survives_refresh_external_changes_and_failed_save_and_undo_loads_latest(self):
        save = Mock(return_value=False)
        page = self.settings(on_cooldown=save, on_defaults=Mock(), on_export=Mock(), on_import=Mock())
        page.normal_minutes_edit.setText('13')
        page.threshold_edit.setText('70')
        page.save_defaults_button.click()
        self.assertFalse(page.restore_defaults_button.isEnabled())
        self.assertTrue(page.restore_cooldown_button.isEnabled())
        revised = CooldownPolicy('account', 9, 22)
        page.refresh(self.targets, {'threshold': '70.00', 'margin_threshold': None}, revised)
        self.assertIn('草稿', page.cooldown_note.text())
        self.assertEqual((page.scope_box.currentData(), page.normal_minutes_edit.text(), page.spug_minutes_edit.text()), ('shared', '13', '30'))
        for button in (page.import_button, page.export_button):
            self.assertFalse(button.isEnabled())
            self.assertIn('间隔', button.toolTip())
        page.save_cooldown_button.click()
        self.assertIn('未保存', page.cooldown_note.text())
        self.assertTrue(page.has_unsaved_settings())
        page.restore_cooldown_button.click()
        self.assertEqual((page.scope_box.currentData(), page.normal_minutes_edit.text(), page.spug_minutes_edit.text()), ('account', '9', '22'))
        self.assertFalse(page.has_unsaved_settings())
        self.assertTrue(page.import_button.isEnabled() and page.export_button.isEnabled())

    def test_small_screen_general_settings_are_scrollable_and_transfer_reachable(self):
        page = self.settings(on_export=Mock())
        page.resize(565, 315)
        self.host.resize(565, 315)
        self.host.show()
        page.tabs.setCurrentIndex(1)
        self.app.processEvents()
        scroll = page.tabs.currentWidget()
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        scroll.ensureWidgetVisible(page.export_button)
        self.app.processEvents()
        self.assertFalse(page.export_button.visibleRegion().isEmpty())

    def test_history_retains_independent_results_for_qq_and_direct_mail(self):
        page = HistoryPage(self.host)
        failed = self.row(3, channel="QQ · 业务群", result="QQ 接口拒绝（429）")
        receipt = self.row(4, channel="邮件 · 本人", result="SMTP 服务已受理")
        page.refresh([failed, receipt])
        self.assertEqual([page.table.item(row, 6).text() for row in (0, 1)], [receipt["result"], failed["result"]])
        self.assertIn("不代表手机", page.table.horizontalHeaderItem(6).toolTip())

    def test_cooling_history_keeps_original_trigger_and_marks_only_delivery_not_sent(self):
        page = HistoryPage(self.host)
        result = "未发送：Spug 直发凭证处于 30 分钟冷却，仅记录，不补发。"
        page.refresh([self.row(7, unit="%", actual="97.50", threshold="100", channel="Spug 直发 · 值班",
                               reason="保证金比达到或低于阈值", result=result, title='保证金告警', message='本机文字快照')])
        self.assertEqual(page.table.item(0, 2).text(), "保证金比达到或低于阈值")
        self.assertEqual(page.table.item(0, 6).text(), result)
        self.assertIn(result, page.detail.text())
        self.assertNotIn("风险解除", page.detail.text())
        self.assertIn("不代表风险解除", page.table.horizontalHeaderItem(6).toolTip())
        description = page._description(0)
        self.assertIn('语音短标题（仅勾选语音时使用）：保证金告警', description)
        self.assertIn('文字正文快照（仅勾选文字通道时使用，不作语音播报）：\n本机文字快照', description)

    def test_only_target_alias_and_channel_are_displayed(self):
        page = self.settings()
        page.refresh([dict(self.targets[0], webhook="private.invalid", password="SENSITIVE-SENTINEL")])
        self.assertEqual(page.table.columnCount(), 3)
        for column in range(2):
            item = page.table.item(0, column)
            self.assertNotIn("SENSITIVE", item.text() + item.toolTip())
            self.assertNotIn("private.invalid", item.text() + item.toolTip())
        for button in page.row_actions("aa"):
            self.assertNotIn("SENSITIVE", button.text() + button.accessibleName() + button.toolTip())

    def test_autostart_requires_explicit_confirmation_and_verifies_persisted_value(self):
        page = self.settings()
        with patch.object(page, "_confirm_autostart", return_value=False):
            page.autostart.click()
        self.write_reg.assert_not_called()
        self.assertFalse(page.autostart.isChecked())
        self.read_reg.return_value = True
        with patch.object(page, "_confirm_autostart", return_value=True) as confirm:
            page.autostart.click()
            confirm.assert_called_once_with(True)
        self.write_reg.assert_called_once_with(True)
        self.assertTrue(page.autostart.isChecked())
        self.assertIn("仅在此用户登录后启动", page.autostart.toolTip())
        self.assertTrue(page.autostart_note.isHidden())

    def test_read_failure_never_silently_assumed_disabled_and_write_failure_rolls_back(self):
        self.read_reg.side_effect = AutostartError("系统策略禁止读取。")
        page = self.settings()
        self.assertFalse(page.autostart.isEnabled())
        self.assertIn("状态未知", page.autostart_note.text())
        self.read_reg.side_effect = None
        self.read_reg.return_value = True
        page._read_autostart()
        self.assertTrue(page.autostart.isChecked())
        self.write_reg.side_effect = AutostartError("系统策略禁止更改。")
        with patch.object(page, "_confirm_autostart", return_value=True):
            page.autostart.click()
        self.write_reg.assert_called_once_with(False)
        self.assertTrue(page.autostart.isChecked())
        self.assertIn("系统策略禁止更改", page.autostart_note.text())


if __name__ == "__main__":
    unittest.main()
