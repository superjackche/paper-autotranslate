CREATE ROLE "paper-api" LOGIN;
ALTER DATABASE paper_auto OWNER TO "paper-api";
\connect paper_auto
GRANT ALL ON SCHEMA public TO "paper-api";
