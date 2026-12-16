CREATE TABLE IF NOT EXISTS policy_releases (
    version INT PRIMARY KEY,
    digest VARCHAR(64) NOT NULL,
    document JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS policy_head (
    id INT PRIMARY KEY CHECK (id = 1),
    version INT NOT NULL,
    FOREIGN KEY (version) REFERENCES policy_releases(version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
