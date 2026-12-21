"""
Performance profiling and resource consumption benchmarks:
1. Execution time (ms) tracking across integration workloads.
2. Peak RSS memory footprint (MB) monitoring using psutil.
3. CPU utilization (%) calculation.
4. Structured summary report generation and performance threshold assertions.
"""

import os
import time


from core_app.core import crypto_handler as cr
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.local_fs import file_processor as fp


class TestPerformanceProfile:
    def test_performance_profile_bulk_db_operations(self, in_memory_db, performance_tracker):
        """
        Benchmark: Bulk database file registration (100 files) & folder queries.
        Measures execution time, memory delta, and CPU utilization.
        """
        main_db = in_memory_db.main_db
        file_repo = FileRepository(main_db)
        folder_repo = FolderRepository(main_db)

        folder_id = folder_repo.add_folder(1, "PerformanceBulkFolder")

        performance_tracker.start()
        start_ts = time.perf_counter()

        # Insert 100 files into SQLite database repository
        for i in range(100):
            file_name = f"perf_file_{i:04d}.dat"
            file_hash = cr.hash_bytes(f"payload_perf_data_{i}".encode("utf-8"))
            file_repo.add_file(
                folder_id=folder_id, name=file_name, modif_date_ts=time.time(), file_hash=file_hash, size=1024 * (i + 1)
            )

        contents = folder_repo.get_folder_contents(folder_id)
        assert len(contents["files"]) == 100

        elapsed_ms = (time.perf_counter() - start_ts) * 1000.0
        metrics = performance_tracker.stop()
        mem_delta = metrics["peak_memory_mb"] - performance_tracker.start_mem_mb

        print("\n--- [PERFORMANCE BENCHMARK: BULK DB INSERT (100 items)] ---")
        print(f"Execution Time: {elapsed_ms:.2f} ms")
        print(f"Peak RSS Memory: {metrics['peak_memory_mb']:.2f} MB")
        print(f"Memory Delta: {mem_delta:.2f} MB")
        print(f"CPU Utilization: {metrics['cpu_utilization']:.1f}%")

        # Threshold assertions
        assert elapsed_ms < 5000.0, f"Bulk DB insertions exceeded threshold: {elapsed_ms:.2f} ms"
        assert mem_delta < 100.0, f"Memory delta exceeded threshold: {mem_delta:.2f} MB"

    def test_performance_profile_search_and_fts_rebuild(self, in_memory_db, performance_tracker):
        """
        Benchmark: FTS5 search index rebuild & batch query performance.
        """
        main_db = in_memory_db.main_db
        file_repo = FileRepository(main_db)
        folder_repo = FolderRepository(main_db)

        f_id = folder_repo.add_folder(1, "SearchBenchFolder")
        for i in range(50):
            file_repo.add_file(
                folder_id=f_id,
                name=f"document_report_q{i % 4}_{i}.pdf",
                modif_date_ts=time.time(),
                file_hash=f"hash_search_{i}",
                size=2048,
            )

        performance_tracker.start()
        start_ts = time.perf_counter()

        # Rebuild FTS index
        main_db.rebuild_search_index()

        # Perform 10 batch search queries
        matches_found = []
        for _ in range(10):
            file_repo.search_db_items(
                "report_q1",
                base_folder_id=1,
                progress_callback=lambda batch: matches_found.extend(batch.get("files", [])),
            )

        elapsed_ms = (time.perf_counter() - start_ts) * 1000.0
        metrics = performance_tracker.stop()

        print("\n--- [PERFORMANCE BENCHMARK: FTS REBUILD & SEARCH] ---")
        print(f"Execution Time: {elapsed_ms:.2f} ms")
        print(f"Peak RSS Memory: {metrics['peak_memory_mb']:.2f} MB")
        print(f"Total Matches Found: {len(matches_found)}")

        assert elapsed_ms < 3000.0, f"FTS rebuild and search exceeded threshold: {elapsed_ms:.2f} ms"

    def test_performance_profile_crypto_chunk_streaming(self, tmp_path, performance_tracker):
        """
        Benchmark: AES-256-GCM chunk encryption and decryption throughput for 10MB payload.
        """
        test_file = tmp_path / "10mb_perf_input.dat"
        chunk_data = b"0123456789ABCDEF" * (64 * 1024)  # 1MB block
        with open(test_file, "wb") as f:
            for _ in range(10):
                f.write(chunk_data)

        file_path = str(test_file)
        file_size = os.path.getsize(file_path)
        assert file_size == 10 * 1024 * 1024

        performance_tracker.start()
        start_ts = time.perf_counter()

        # 1. Hashing
        file_hash = cr.hash_data(file_path)
        key = cr.generate_key(file_hash[:32], file_hash[-32:])

        # 2. Chunking & Encryption
        encrypted_parts = []
        for _part_num, encrypted_bytes in fp.stream_split_and_encrypt(file_path, key):
            encrypted_parts.append(encrypted_bytes)

        # 3. Chunk Decryption
        decrypted_parts = []
        for part_bytes in encrypted_parts:
            decrypted = cr.decrypt(part_bytes, key)
            decrypted_parts.append(decrypted)

        elapsed_ms = (time.perf_counter() - start_ts) * 1000.0
        metrics = performance_tracker.stop()

        mb_processed = file_size / (1024 * 1024)
        throughput_mb_s = mb_processed / (elapsed_ms / 1000.0)

        print("\n--- [PERFORMANCE BENCHMARK: 10MB CRYPTO CHUNKING & AES-256-GCM] ---")
        print(f"Execution Time: {elapsed_ms:.2f} ms")
        print(f"Throughput: {throughput_mb_s:.2f} MB/s")
        print(f"Peak RSS Memory: {metrics['peak_memory_mb']:.2f} MB")

        # Threshold assertion: Should process 10MB in less than 3 seconds
        assert elapsed_ms < 3000.0, f"Crypto processing too slow: {elapsed_ms:.2f} ms"
