CREATE TABLE IF NOT EXISTS support_operations (
    operation_id VARCHAR(36) PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL,
    conversation_id BIGINT UNSIGNED NOT NULL,
    source_message_id BIGINT UNSIGNED NOT NULL,
    kind VARCHAR(32) NOT NULL,
    revision INT NOT NULL,
    payload JSON NOT NULL,
    policy_version INT NULL,
    status VARCHAR(24) NOT NULL,
    expires_at DATETIME NOT NULL,
    request_hash VARCHAR(64) NULL,
    receipt JSON NULL,
    UNIQUE (conversation_id, source_message_id, kind, revision),
    FOREIGN KEY (conversation_id) REFERENCES conversations(id),
    FOREIGN KEY (source_message_id) REFERENCES messages(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
