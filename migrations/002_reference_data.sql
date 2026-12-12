-- 002_reference_data.sql
-- Rows the platform cannot run without.

INSERT INTO accounts (kind, name) VALUES
    ('system', 'cash_in'),       -- source of every top-up
    ('system', 'cash_out'),      -- destination of every withdrawal
    ('system', 'fee_revenue');   -- destination of every fee

INSERT INTO risk_rules (code, description, action, threshold_amount, threshold_count, window_seconds) VALUES
    ('large_amount',
     'Single transfer at or above threshold_amount paise',
     'hold', 5000000, NULL, NULL),
    ('velocity',
     'threshold_count or more transfers out of the same wallet within window_seconds',
     'flag', NULL, 10, 300),
    ('new_payee_large',
     'First ever transfer from this wallet to this account, at or above threshold_amount paise',
     'flag', 1000000, NULL, NULL);

INSERT INTO job_locks (job_name) VALUES
    ('reconciliation'),
    ('risk_flag_explanations');
