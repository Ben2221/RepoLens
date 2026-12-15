-- Runs once, on first initialisation of the Postgres volume.
-- Creates a separate database for the integration test suite so tests can
-- freely create/drop schema without touching development data.
CREATE DATABASE repolens_test OWNER repolens;
