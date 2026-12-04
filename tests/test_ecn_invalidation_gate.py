from __future__ import annotations

import unittest

from factory_sop_rag.ecn_document_ledger import ClauseRecord
from factory_sop_rag.ecn_invalidation_gate import (
    EcnInvalidationGateService,
    PipelineCycleError,
    SessionCitationRef,
    validate_pipeline_dag,
)
from factory_sop_rag.sop_chunk_searcher import SearchResult


class TestEcnInvalidationGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = EcnInvalidationGateService(
            code_version="0.1.0",
            max_entries=16,
            ttl_seconds=600,
        )
        self.sample_result = SearchResult(
            status="OK",
            query_fingerprint="fp-wb02",
            authorized_pool_size=3,
            blocked_by_clearance_count=1,
            filtered_superseded_count=1,
            hits=(),
        )

    def test_trap_54_dag_cycle_and_config_cache_invalidation(self) -> None:
        """TRAP-54: Detect stage DAG cycles and invalidate stale cache on config, code, or ECN digest changes."""
        with self.assertRaises(PipelineCycleError) as ctx:
            validate_pipeline_dag(
                {
                    "query_rewrite": ["ips_rerank"],
                    "acl_filter": ["query_rewrite"],
                    "ips_rerank": ["acl_filter"],
                }
            )
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

        base_key = self.gate.build_cache_key(
            config_payload={"rrf_k": 45, "ips_gamma": 0.65},
            clearance_epoch="clr-v1",
            ecn_epoch_digest="ecn-v1",
            query_fingerprint="fp-wb02",
        )
        self.gate.store_cache("ENG-WB-101", "LINE-WB02", base_key, self.sample_result, now_ts=1000.0)
        hit_lookup = self.gate.lookup_cache("ENG-WB-101", "LINE-WB02", base_key, now_ts=1010.0)
        self.assertEqual(hit_lookup.cache_status, "HIT")
        self.assertIsNotNone(hit_lookup.cached_result)

        changed_cfg_key = self.gate.build_cache_key(
            config_payload={"rrf_k": 60, "ips_gamma": 0.65},
            clearance_epoch="clr-v1",
            ecn_epoch_digest="ecn-v1",
            query_fingerprint="fp-wb02",
        )
        stale_lookup = self.gate.lookup_cache(
            "ENG-WB-101", "LINE-WB02", changed_cfg_key, now_ts=1020.0
        )
        self.assertEqual(stale_lookup.cache_status, "INVALIDATED_STALE")
        self.assertIsNone(stale_lookup.cached_result)
        self.assertTrue(any("config_hash" in reason for reason in stale_lookup.invalidation_reasons))

    def test_ecn_epoch_change_invalidates_cached_retrieval(self) -> None:
        key_v1 = self.gate.build_cache_key(
            config_payload={"rrf_k": 45},
            clearance_epoch="clr-v1",
            ecn_epoch_digest="ecn-epoch-1",
            query_fingerprint="fp-wb02",
        )
        self.gate.store_cache("ENG-WB-101", "LINE-WB02", key_v1, self.sample_result, now_ts=2000.0)
        key_v2 = self.gate.build_cache_key(
            config_payload={"rrf_k": 45},
            clearance_epoch="clr-v1",
            ecn_epoch_digest="ecn-epoch-2",
            query_fingerprint="fp-wb02",
        )
        lookup = self.gate.lookup_cache("ENG-WB-101", "LINE-WB02", key_v2, now_ts=2005.0)
        self.assertEqual(lookup.cache_status, "INVALIDATED_STALE")
        self.assertTrue(any("ecn_epoch" in reason for reason in lookup.invalidation_reasons))

    def test_inspect_session_citations_detects_superseded_clauses(self) -> None:
        prior = [
            SessionCitationRef(
                clause_id="SOP-WB-204#R2-C2",
                doc_id="SOP-WB-204",
                rev="R2",
                ecn_id="ECN-2026-0412",
            )
        ]
        live_clauses = [
            ClauseRecord(
                clause_id="SOP-WB-204#R2-C2",
                doc_id="SOP-WB-204",
                rev="R2",
                ecn_id="ECN-2026-0412",
                status="SUPERSEDED",
                station="WB",
                fab_lines=("LINE-WB02",),
                clearance_level="L2_LINE",
                step_phase="parameter_limit",
                title="旧版R2",
                content="78mW",
            ),
            ClauseRecord(
                clause_id="SOP-WB-204#R3-C2",
                doc_id="SOP-WB-204",
                rev="R3",
                ecn_id="ECN-2026-0501",
                status="ACTIVE",
                station="WB",
                fab_lines=("LINE-WB02",),
                clearance_level="L2_LINE",
                step_phase="parameter_limit",
                title="新版R3",
                content="72mW",
            ),
        ]
        result = self.gate.inspect_session_citations(prior, live_clauses, "ecn-epoch-2")
        self.assertEqual(result.status, "STALE_CITATION_DETECTED")
        self.assertTrue(result.requires_re_retrieval)
        self.assertEqual(len(result.invalidated_items), 1)
        self.assertEqual(
            result.invalidated_items[0].replacement_clause_ids,
            ("SOP-WB-204#R3-C2",),
        )

    def test_valid_session_citations_pass_without_reretrieval(self) -> None:
        prior = [
            SessionCitationRef(
                clause_id="SOP-WB-204#R2-C2",
                doc_id="SOP-WB-204",
                rev="R2",
                ecn_id="ECN-2026-0412",
            )
        ]
        live_clauses = [
            ClauseRecord(
                clause_id="SOP-WB-204#R2-C2",
                doc_id="SOP-WB-204",
                rev="R2",
                ecn_id="ECN-2026-0412",
                status="ACTIVE",
                station="WB",
                fab_lines=("LINE-WB02",),
                clearance_level="L2_LINE",
                step_phase="parameter_limit",
                title="现行R2",
                content="78mW",
            )
        ]
        result = self.gate.inspect_session_citations(prior, live_clauses, "ecn-epoch-1")
        self.assertEqual(result.status, "CITATIONS_VALID")
        self.assertFalse(result.requires_re_retrieval)

    def test_ttl_expiration_invalidates_cached_entry(self) -> None:
        key = self.gate.build_cache_key(
            config_payload={"rrf_k": 45},
            clearance_epoch="clr-v1",
            ecn_epoch_digest="ecn-v1",
            query_fingerprint="fp-ttl",
        )
        self.gate.store_cache("ENG-WB-101", "LINE-WB02", key, self.sample_result, now_ts=100.0)
        expired = self.gate.lookup_cache("ENG-WB-101", "LINE-WB02", key, now_ts=800.0)
        self.assertEqual(expired.cache_status, "INVALIDATED_TTL")
        self.assertIsNone(expired.cached_result)

    def test_self_loop_pipeline_stage_rejected(self) -> None:
        with self.assertRaises(PipelineCycleError) as ctx:
            self.gate.update_pipeline_dag({"multi_recall": ["multi_recall"]})
        self.assertEqual(ctx.exception.cycle_path, ["multi_recall", "multi_recall"])


if __name__ == "__main__":
    unittest.main()
