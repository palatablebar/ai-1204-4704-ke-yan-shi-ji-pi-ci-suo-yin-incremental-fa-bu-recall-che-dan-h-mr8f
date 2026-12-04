"""M7 快照台账核验器单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from reagent_index_ops.batch_ingestor import BatchIngestorService
from reagent_index_ops.core.index_catalog import IndexCatalog
from reagent_index_ops.epoch_switcher import EpochSwitcherService
from reagent_index_ops.inverted_delta import InvertedDeltaService
from reagent_index_ops.recall_revoker import RecallRevokerService
from reagent_index_ops.search_executor import SearchExecutorService, SearchRequest
from reagent_index_ops.segment_committer import SegmentCommitterService
from reagent_index_ops.snapshot_journal import JournalEventType, SnapshotJournalService


class TestSnapshotJournal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="reagent_m7_")
        self.catalog = IndexCatalog(Path(self._tmp.name) / "m7.sqlite3")
        self.ingestor = BatchIngestorService()
        self.delta_builder = InvertedDeltaService()
        self.committer = SegmentCommitterService(self.catalog)
        self.revoker = RecallRevokerService(self.catalog)
        self.switcher = EpochSwitcherService(self.catalog)
        self.searcher = SearchExecutorService(self.catalog, delta_service=self.delta_builder)
        self.journal = SnapshotJournalService(self.catalog)

        sample_dir = Path(__file__).resolve().parents[1] / "sample_data"
        base_seg = self.delta_builder.build_segment(
            self.ingestor.ingest_file(sample_dir / "baseline_reagent_catalog.json").accepted
        )
        self.r1 = self.committer.commit_delta(base_seg, expected_lock_version=0)
        self.journal.record_commit(self.r1)

    def tearDown(self) -> None:
        self.catalog.close()
        self._tmp.cleanup()

    def test_hash_chain_links_commit_revoke_rollback_and_verify(self) -> None:
        sample_dir = Path(__file__).resolve().parents[1] / "sample_data"
        delta_seg = self.delta_builder.build_segment(
            self.ingestor.ingest_file(sample_dir / "delta_lot_changes.json").accepted
        )
        r2 = self.committer.commit_delta(delta_seg, expected_lock_version=1)
        e2 = self.journal.record_commit(r2)

        rev = self.revoker.revoke_lots(lot_ids=["LOT-ACN-2026B"], reason="台账链测召回")
        e3 = self.journal.record_revocation(rev)
        sw = self.switcher.execute_rollback_plan(rev.rollback_plan)
        e4 = self.journal.record_epoch_switch(sw)

        resp = self.searcher.execute_query(SearchRequest(query="乙腈 75-05-8", top_k=3))
        e5 = self.journal.record_search_verification(resp, note="回滚后验收")

        self.assertEqual(e2.event_type, JournalEventType.COMMIT)
        self.assertEqual(e3.event_type, JournalEventType.REVOKE)
        self.assertEqual(e4.event_type, JournalEventType.ROLLBACK)
        self.assertEqual(e5.event_type, JournalEventType.VERIFY)
        self.assertEqual(e3.prev_hash, e2.entry_hash)
        self.assertEqual(e4.prev_hash, e3.entry_hash)
        self.assertEqual(e5.prev_hash, e4.entry_hash)

    def test_consistency_proof_passes_all_five_dimensions(self) -> None:
        proof = self.journal.verify_consistency()
        self.assertTrue(proof.consistent)
        self.assertEqual(len(proof.checks), 5)
        self.assertTrue(all(check.passed for check in proof.checks))
        self.assertEqual(proof.active_generation_id, "GEN-0001")

    def test_tampered_journal_entry_breaks_consistency_proof(self) -> None:
        self.catalog._conn.execute(
            "UPDATE snapshot_journal SET payload_json = '{\"tampered\":true}' WHERE seq_no = 1"
        )
        proof = self.journal.verify_consistency()
        self.assertFalse(proof.consistent)
        chain_check = next(c for c in proof.checks if c.dimension == "journal_hash_chain")
        self.assertFalse(chain_check.passed)

    def test_stale_cache_detected_by_cache_hygiene_dimension(self) -> None:
        # 人工注入一条过时世代缓存记录，核验台账能精准揪出陈旧缓存
        self.catalog.put_cached_query(
            generation_id="GEN-0000",
            tombstone_digest="stale-tomb",
            policy_digest="stale-policy",
            query_signature="sig-stale",
            response_payload={"hits": []},
        )
        proof = self.journal.verify_consistency()
        self.assertFalse(proof.consistent)
        cache_check = next(c for c in proof.checks if c.dimension == "cache_hygiene")
        self.assertFalse(cache_check.passed)

    def test_tombstone_digest_mismatch_detected(self) -> None:
        self.catalog._conn.execute(
            "UPDATE index_state SET tombstone_digest = 'corrupted-digest' WHERE state_id = 1"
        )
        proof = self.journal.verify_consistency()
        self.assertFalse(proof.consistent)
        tomb_check = next(c for c in proof.checks if c.dimension == "tombstone_digest")
        self.assertFalse(tomb_check.passed)

    def test_record_rejected_commit_preserves_monotonic_lock_version(self) -> None:
        sample_dir = Path(__file__).resolve().parents[1] / "sample_data"
        delta_seg = self.delta_builder.build_segment(
            self.ingestor.ingest_file(sample_dir / "delta_lot_changes.json").accepted
        )
        rejected = self.committer.try_commit_delta(delta_seg, expected_lock_version=0)
        entry = self.journal.record_commit(rejected)
        self.assertEqual(entry.event_type, JournalEventType.COMMIT_REJECTED)
        proof = self.journal.verify_consistency()
        self.assertTrue(proof.consistent)


if __name__ == "__main__":
    unittest.main()
