"""The frozen byte pins generated from v0.5.1, with no tag required in CI."""
import ast
import hashlib
from pathlib import Path

from caduceus.health import oura, oura_metrics, trends

ROOT = Path(__file__).resolve().parents[1]

W = {
    'caduceus/health/oura.py': 'd0f67699e5ac91d09dfc2c210421bb977e79436a911d28bbe8ad99b76bc982a9',  # sync_oura passes reread_days (default 2) on
    # Changed after 0.10.0: late, unreadable and part-day data are kept (tests/test_import_gaps.py); _sync_start takes reread_days.
    'caduceus/health/hae.py': '96cdae5c5191e3d2c4da2b262fbd4bb778bfc24c0f9588851b4f3f81cb6978f7',
    'caduceus/core/sources.py': '3aeb088bc9a477821d7a0b695c47677b8241b237ac1ab2b89cc7aa4017805062',
    'caduceus/core/jobs.py': '63f52e0e327ad05ff97b5d9214adcfebc5254e7d66b8f755dbabadf602f96ef4',
    'caduceus/core/contracts.py': '8a578e498908e06540f9e003acfe039e6b0b4debeb8284d4b009f3bf1218414c',
    'caduceus/core/schema/samples/20_samples.sql': '796d8bedccbd8bb2e3b0abafc5fb9692ecff674fa13ac2484cc2bbd7f15ab698',
    'caduceus/core/schema/samples/21_oura.sql': '8cbc408587055a7af7538cb85717500c6d22e646a8b9673f2f1aa060cf1063f2',
}
F = {
    'caduceus/core/db.py': {
        'SCHEMA': 'ea688acb5cbc5479608423dec2522922611db2a70e429341a19247bd7158131c',
        'SCHEMA_VERSION': 'b5e8357a1a238f42540fc80fe8d7f2386915816be606b27f20887301f03ea1aa',
        '_WRITE': 'bd891036fbeb9ad7601e13b6e60c6e5b4f4444724c4a4e16d7ea20947f320400',
        'connect': 'e80704833248dfe97804b5a85c2724e85e4d0e0782bb43deee5240da58a30702',
        'apply_schema': 'ffb14039cf79f44ec1e3627b2d3b514a627c7c5327752c3a8a849b8308da5187',
        'open_vault': '23653703176e056903b792de09046054d0c87d5abbb75b409bdcbd7203d003b0',
        # Results stored without their value get it once from their own record (tests/test_records_nothing_lost.py).
        '_migrate_vault': '99523f4fd6932b019a3cc7aa8093194f1eb14028c96e1dd0bfdcba92579de5a6',
        '_reindex_reports': '936a4b56604429e5f781b9ebfc5abfcba9d0b64c7e53fb99772695640fd233a5',
        '_reindex_observation_ranges': '9b39dc54780a48672510d622ee8c69f1acfba23e107ecf45a609602418f68919',
        '_migrate_samples': '7f78a528166393839697fe45d4ca9de58adc93d0c8615524f45a8868633befee',
        'db_dir': 'adf944d8d51fa3896dc4fcd27458f1e4e58eb9f0f981920b3110346f8c5a0eea',
        'write_txn': '3276f5837b748bb49ec1289600e159b81976933e1f925bcc11e1952a10d2e14d',
    },
    'caduceus/health/trends.py': {
        # trend/4: stored rollups are rebuilt once with the units and last-day rule below.
        'CALC_VERSION': '95240736a9155b2197e534ad3c2ba5bab7ef03d05a8fc141f958a2714dcbb1b1',
        'ROLLUP_MARK': '31c10126171172d208ba320c5d3a65de65c4fd940843b92e9ca55352f2130b63',
        'METRICS': '57819d56f8f80eb12eb0510f6f88930a828b2690f172563fcbda03764391fc0f',
        'DEFAULT_PREFERENCE': '3c9f39ec9a80bfac9d885079abb8857f94b442f27d8c989f02fc40120dec20cb',
        '_PROVIDERS': '43fe178c1b27380be9d015c1bd3deb7f9fa3383b482d4cce953061199ede2f39',
        'PREFERENCE_WARNING': '0171288f7996f5633ead73ed1ebdd00d922243869afc4b537141bc4d5e52f0ae',
        'parse_preference': '4eee639f13cb68554851019ab10a17e764f0ead3f50327c3de87b5da6184a48c',
        '_preference_json': '066d8ea7421aac76f0214cbe362c87b53a5353acf6b3115e685d451d8e5dfc23',
        '_version': '44dc0a5f56ce5d5fa19c8c3ea7b77d8c190cec9768f2523d23cda12aaf672594',
        'type_id': '63c87a6a812c61601f4e2539cf4429435d80cdf6e7e161dcf3290692dc4a0575',
        '_known_types': '274997a3beb90963d39a4e6fc23e0a97b84f8593a51af3d463dcd185df063af4',
        '_version_mismatch': '507a81f349151d428516a3b412fb0b39460f65084b50e71484433666a9927e06',
        'rollups_stale': '7d29ff9dd569700f50c91db01bb3b4132e293a579e034e6ee2a49d5817ef1369',
        'sleep_morning': '2eca00423a2c55998568b3e4d1e9853c2edeee9b4bca6dbaafa26293ec9545c1',
        # trend/4: reads Cal and st, body fat in percent, largest total on Apple's last day where Apple ranks best.
        # Of the Apple rows of one type and day (or night), only the newest whole export's count.
        '_rollup_rows': '3fe8170305b09edef6be98a9f72411ad4f9b3eb8fcb6e549a6ab8ce306d1686b',
        '_replace_rollups': 'a7974bd9900408899dc400e7225fc6503353c846132af9990d3dcf3f8628ba57',
        'recompute_rollups': '53f7ec41fcfbdc1e79ed9bb1ba46f76e6161bf3aecf12af0fe5a8366963854d1',
        'rebuild_rollups': 'fc14f35e23a078c64724b5d03fb689f1e4783b4d22e58aa3e8e8c843c191f079',
        '_day': 'eeb874d7f4eb85c80d050473b16b0cc9ecfbcc08176b4c0afa795978cdbfc82c',
        '_bound': '1b6b5bd7e4231e49bb13cfa7948d191b22b242c376c0716c2178c06e55973d18',
        'coverage': '7ed40566d77bfa10c10e45b930e2749382990b5af08c1166a4b1c3205251a75f',
        'metrics': '9a02b2a81b296f1f784513d6b34be09e67c50780272185928f666fcf6ebf5e54',
        'trend': 'a954cdfd67758babcb080713c515378249831628bcd627d63a2856fb4dbec434',
        '_slope': '1acee824afdaf3d8f72855d78ee7c1c4eac29a6606d6c9ac6486a45b863f3387',
        '_window': '4f28c5009e9ea98b5a4e73825d1460bdaa40047df52f112851a3169bcf0b73a0',
        'compare_windows': 'c8c372ae98a52fb18e8326d9e0ffc90a04af1b7737a54aca49e0d08ad3bb512c',
        # Steps compare the last three full days, not today's half day or one its source left unfinished (tests/test_trends.py).
        'daily_check': '0bfe5a4f7061bad4ac66e420e21c8bcf3bdd131706832ab2c45be6c3454389f6',
        '_tick': '7826648fef53941b7265323c1e2bf9368467d53617c7415a11aae065b5cad0d2',
        '_when': '2cfe401c9d72bc31170673daca5025c843e9a297a598a15b8d32b8ad31e6d50c',
        # Labels of medicines under a chart no longer overlap (tests/test_records_truth.py).
        'trend_svg': 'b481de516ccc8f50f4bb171067589dbb856f77561229df6ada9515f84ab23bd0',
        '_xml_text': 'f7bd2ad94130850997fc1da618ead29ff838fafae467c70a34ac0097b2257c2c',
    },
    'caduceus/ops.py': {
        '_sync_job': '8da0dfa919da85446f59d236d47263ee27ab17e78ca9dd45d3a8c90abb6b2045',
        '_sync': '9151f91ae0267a2e44d7981fe3140d3c9acf7f4076e48526f4662a24092b87d6',
        '_refresh_rollups': 'feedc3c8d21809d50c204a7ae232c9ce5bc7f033b5e7feccb55cd483ca98f28c',
        '_erase': '0d6fa63b3a26af8ad6fb7708464397639d1ca9d4cd2c410b69838128ef3d5530',
        '_ERASE_FILES': '41a85c9d80bdfdbf35466e99d52d26086a7d93f25452e7e7df64470717ff4226',
        '_sync_oura.run:oura.sync_oura': '052c922ca11aad31c06276be0dc6e40b7318e14e44110b82755477e0d3ff0be0',  # passes reread_days=14
    },
}


def _source_objects(source):
    objects = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
        else:
            continue
        objects[name] = ast.get_source_segment(source, node).encode()
        if name == "_sync_oura":
            call = next(child for child in ast.walk(node) if isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Attribute)
                        and isinstance(child.func.value, ast.Name) and child.func.value.id == "oura"
                        and child.func.attr == "sync_oura")
            objects["_sync_oura.run:oura.sync_oura"] = ast.get_source_segment(source, call).encode()
    return objects


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def test_frozen_whole_files():
    for path, expected in W.items():
        assert _sha((ROOT / path).read_bytes()) == expected, path


def test_frozen_objects():
    for path, objects in F.items():
        actual = _source_objects((ROOT / path).read_text(encoding="utf-8"))
        for name, expected in objects.items():
            assert _sha(actual[name]) == expected, (path, name)


def test_extension_registry_disjoint_from_frozen_rollups():
    assert oura.PARSER_VERSION == "1"
    assert not (oura_metrics.NEW_METRICS.keys() & trends.METRICS.keys())
