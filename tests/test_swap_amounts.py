"""Executed pool amounts must never include router gas refunds."""
import copy
import unittest
from unittest.mock import patch

import trades
from assets import MASTER_RAW
from scripts.project_runtime import canonical_address

POOL = trades.PRIMARY
POOL_RAW = canonical_address(POOL)
WALLET = '0:e1724fdf86c384cb0bae384ed15f3f5d7cf8715edc2ad71b9529d6cde43403d6'


def transaction():
    # Regression from the confirmed sale db64f57c... on 2026-12-11:
    # action ton_out=281021309; actual pool amount_out=7068016 nanotons.
    return {'hash': 'db64f57cce59f232737866b65118da7b4ff72e333a8b67a03b9d529cc4f71cb1',
            'account': {'address': POOL_RAW}, 'success': True, 'aborted': False,
            'utime': 1797016105, 'lt': 122508130000044,
            'in_msg': {'bounced': False},
            'out_msgs': [{'source': {'address': POOL_RAW}, 'destination': None,
                          'decoded_op_name': 'dedust_swap', 'decoded_body': {
                'asset_in': {'sum_type': 'Jetton', 'jetton': {
                    'workchain_id': 0, 'address': MASTER_RAW.split(':')[1]}},
                'asset_out': {'sum_type': 'Native'},
                'amount_in': '300000000', 'amount_out': '7068016',
                'field4': {'sender_addr': WALLET}}}]}


class SwapAmountsTests(unittest.TestCase):
    def test_real_sale_excludes_refund_even_if_action_summary_is_inflated(self):
        event = {'in_progress': False, 'transaction': transaction(),
                 'actions': [{'type': 'JettonSwap', 'status': 'ok',
                              'JettonSwap': {'ton_out': 281021309}}]}
        rows = list(trades.swap_rows(event, POOL))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['tokenAmount'], '0.3')
        self.assertEqual(rows[0]['ton'], '0.007068016')
        self.assertEqual(rows[0]['wallet'], WALLET)
        self.assertEqual(rows[0]['amountSource'], 'dedust_swap')

    def test_buy_uses_executed_pool_input(self):
        tx = transaction()
        body = tx['out_msgs'][0]['decoded_body']
        body['asset_in'], body['asset_out'] = body['asset_out'], body['asset_in']
        body['amount_in'], body['amount_out'] = '1000000000', '42000000000'
        row = trades.dedust_row(tx, POOL)
        self.assertEqual((row['kind'], row['tokenAmount'], row['ton']), ('buy', '42', '1'))

    def test_failed_bounced_other_token_and_missing_log_are_not_trades(self):
        for change in ('failed', 'aborted', 'bounced', 'other-token', 'no-log'):
            tx = transaction()
            if change == 'failed': tx['success'] = False
            elif change == 'aborted': tx['aborted'] = True
            elif change == 'bounced': tx['in_msg']['bounced'] = True
            elif change == 'other-token':
                tx['out_msgs'][0]['decoded_body']['asset_in']['jetton']['address'] = 'a'*64
            else: tx['out_msgs'] = []
            with self.subTest(change=change):
                self.assertIsNone(trades.dedust_row(tx, POOL))

    def test_wrong_pool_log_source_and_ambiguous_logs_fail_closed(self):
        for change in ('account', 'source', 'duplicate'):
            tx = transaction()
            if change == 'account': tx['account']['address'] = '0:'+'a'*64
            elif change == 'source': tx['out_msgs'][0]['source']['address'] = '0:'+'a'*64
            else: tx['out_msgs'].append(copy.deepcopy(tx['out_msgs'][0]))
            with self.subTest(change=change), self.assertRaises(ValueError):
                trades.dedust_row(tx, POOL)

    def test_pool_pages_supply_proofs_to_live_and_history_parsers(self):
        with patch.object(trades, 'fetch', return_value={'transactions': [transaction()]}) as fetch:
            page = trades.pool_page(POOL, 122508130000045)
        self.assertIn('/blockchain/accounts/', fetch.call_args.args[0])
        self.assertIn('before_lt=122508130000045', fetch.call_args.args[0])
        self.assertEqual(page['next_from'], 0)
        self.assertEqual(list(trades.swap_rows(page['events'][0], POOL))[0]['ton'], '0.007068016')


if __name__ == '__main__':
    unittest.main()
