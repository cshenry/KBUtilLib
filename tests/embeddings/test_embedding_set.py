import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pytest

from kbutillib.domains.ai.embeddings import EmbeddingSet, SkippedError

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_SCHEMA_SHA256 = "a486d1c1c933861e0d20923e42f11ff6fff4d33ee31731aa8039dd53d96d6296"

# KBDL tests/fixtures/embedding_set_v1.sha256 at 56f453f.
_FIXTURE_SHA256 = """
bb1ad32acc13c36edeef8bf80ebbf8c92ef663f0ee2869e8a6a31814280beaaa  embedding_set_v1/bad-big-endian/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-big-endian/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-big-endian/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-big-endian/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-blank-id/first.npy
e9e606611a92f87cb20791e5f0ca20edafcf30152863f32897ea05431d11b6ef  embedding_set_v1/bad-blank-id/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-blank-id/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-blank-id/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-crlf/first.npy
9e31d8ce7a65d206952ddf97af81a3fdbc0c9816b7dc3de2d5c1243a7d4232d2  embedding_set_v1/bad-crlf/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-crlf/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-crlf/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-duplicate-id/first.npy
688f6f5117f026df68371dc6a2698337cdcc403dec2e642a1d987cb32cf664d7  embedding_set_v1/bad-duplicate-id/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-duplicate-id/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-duplicate-id/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-duplicate-key/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-duplicate-key/ids.txt
df7f4aa3c330208defb8d4378d4eca46bdaeab5b7369414f060b9d1ed11765d3  embedding_set_v1/bad-duplicate-key/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-duplicate-key/second.npy
e082edf53d06f8ab80fc4dff6a4cdbd0987e9a881f858e090689c84594350beb  embedding_set_v1/bad-extra-file/extra.txt
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-extra-file/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-extra-file/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-extra-file/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-extra-file/second.npy
36623896c5c58f515137edd0b8d85bc5a2ad613fa27eac458cf1aeed948a1749  embedding_set_v1/bad-float64/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-float64/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-float64/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-float64/second.npy
026ce09dc258f71dc6870e4dc301f5f848d2f8347e806df6f02840b286b2a96e  embedding_set_v1/bad-fortran/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-fortran/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-fortran/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-fortran/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-inner-key/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-inner-key/ids.txt
c269e0b302db01d3701d62a49dd56a4cf68e29961d5873a3e554d7e9e50ac4a0  embedding_set_v1/bad-inner-key/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-inner-key/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-invalid-layer-selector/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-invalid-layer-selector/ids.txt
dc1b4768c0cbee79423a635ce390e6ca76665ec197dcd38d46e7dc0f3d40bfc0  embedding_set_v1/bad-invalid-layer-selector/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-invalid-layer-selector/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-invalid-model-key/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-invalid-model-key/ids.txt
cecf5e65743354663e41298733847f0f78955362ca9a99e2040159434965aa06  embedding_set_v1/bad-invalid-model-key/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-invalid-model-key/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-invalid-truncation/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-invalid-truncation/ids.txt
0d65ac56ffd809f3d9de71249044d8b7e2f84cb57a091d4f05d98f344b3da50b  embedding_set_v1/bad-invalid-truncation/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-invalid-truncation/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-invalid-utf8/first.npy
117b02388118228b449e5bea0ee3939be8d0089a9ae83fd871a9cf16d2e5b1cc  embedding_set_v1/bad-invalid-utf8/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-invalid-utf8/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-invalid-utf8/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-missing-file/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-missing-file/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-missing-file/manifest.json
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-missing-layer-block/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-missing-layer-block/ids.txt
84d726f3a2fc3bf33d537b3d3d8f5a999f837e4005ed4a42bd25375c303808b0  embedding_set_v1/bad-missing-layer-block/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-missing-layer-block/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-model-list/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-model-list/ids.txt
c075f67aa5cd40d19781bb7a28009090ce165fef107da07de6d488d0c0a13656  embedding_set_v1/bad-model-list/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-model-list/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-n-embedded/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-n-embedded/ids.txt
3eb50fe713b24c252f370979d8aad2b926651f0384b733a9537d2f37232f300c  embedding_set_v1/bad-n-embedded/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-n-embedded/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-n-sequences/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-n-sequences/ids.txt
d2130379b63f96deb4af76e0922e9104bec2ae5575c0bf89a29b89a53b97dde5  embedding_set_v1/bad-n-sequences/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-n-sequences/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-n-skipped/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-n-skipped/ids.txt
4fca5a41aa13a3f0ce14a690c34a9fc862b0beb758bac7acf9d694be373de09c  embedding_set_v1/bad-n-skipped/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-n-skipped/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-n-truncated/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-n-truncated/ids.txt
36d02d843c3086f31822e4b2dcc6102a27f94fd0de997df9643931a62d465a62  embedding_set_v1/bad-n-truncated/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-n-truncated/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-no-final-lf/first.npy
891967c92fe1a0b0cbdd9301277680c6816aaf4cac96eb02e990f39722717c3d  embedding_set_v1/bad-no-final-lf/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-no-final-lf/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-no-final-lf/second.npy
babf8477758fa53564591dec9bdb414de2562593bedb312c25e5a9c65b3026a2  embedding_set_v1/bad-non-finite/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-non-finite/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-non-finite/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-non-finite/second.npy
e33a775e55a666de8fe74086ef4ba5a24839360d6a40f7ffcee631c9fc95da27  embedding_set_v1/bad-one-dimensional/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-one-dimensional/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-one-dimensional/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-one-dimensional/second.npy
b2040b8de37d123d6146a44b7f01235cf955b24a6d2a22291d132ce42433c7f6  embedding_set_v1/bad-row-count/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-row-count/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-row-count/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-row-count/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-schema-version/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-schema-version/ids.txt
302ed384410e0c9cad0f15f82897a230910b6a46372c9bc007938857616d5453  embedding_set_v1/bad-schema-version/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-schema-version/second.npy
2be03c82d1a066d7260eea0cb721d89f6d5b714522e8c0626c05ed10e798bf82  embedding_set_v1/bad-skipped-row/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-skipped-row/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-skipped-row/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-skipped-row/second.npy
e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  embedding_set_v1/bad-subdirectory/extra/empty.txt
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-subdirectory/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-subdirectory/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-subdirectory/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-subdirectory/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-symlink/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-symlink/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-symlink/manifest.json
d1a5d19c7064a99a4cfc08ccaa7e965d3ad78895900c8bfe30d4b09bcac88efc  embedding_set_v1/bad-trailing-bytes/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-trailing-bytes/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-trailing-bytes/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-trailing-bytes/second.npy
c6308f895cfd02ab14a50c2cc40e9ebb55f62a4e19cc97beeb973695b5b58fc8  embedding_set_v1/bad-truncated-payload/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-truncated-payload/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-truncated-payload/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-truncated-payload/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-unknown-skip/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-unknown-skip/ids.txt
fbf6dbbf1a429735a61c2b566faec4b2940646b036ad8fc82473c2981c99d08c  embedding_set_v1/bad-unknown-skip/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-unknown-skip/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-unknown-truncation/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-unknown-truncation/ids.txt
ccb51744373fc6294396824f2ee8a4bb0d6b4f5191696b9c266e78bf188faa82  embedding_set_v1/bad-unknown-truncation/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-unknown-truncation/second.npy
9f42f84285dcd8351b7da90eb36b846d88c112a2139700d5942804157fc78173  embedding_set_v1/bad-width/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-width/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/bad-width/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-width/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-zero-original/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-zero-original/ids.txt
f344ec236746ae211fce2b63687861ca52ec2949f9a6c032bb6546f18638f6a5  embedding_set_v1/bad-zero-original/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-zero-original/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/bad-zero-used/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/bad-zero-used/ids.txt
a377c02be21993d0ee364a5bf2c8cc9185faee5a992cf25e7ef011e9c79e3c5f  embedding_set_v1/bad-zero-used/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/bad-zero-used/second.npy
10d1f657776fb622323847b897c23fee0f68247af51fa79cb294109b15c35aec  embedding_set_v1/good/first.npy
a7e65d84b672a9d843587ef6dd8c4e72a7ddacccb83dad405be4828b9aac5bde  embedding_set_v1/good/ids.txt
14c97ebd4dd4ac8300ed55bec92fc0592426b2cffd7c1544ff2d6141227d44c1  embedding_set_v1/good/manifest.json
503273d927be851adbafbed482760a241fe2a57b9b364beb1b89a66eb8484e3d  embedding_set_v1/good/second.npy
""".strip()


def test_kbdl_contract_hashes():
    repo = _FIXTURES.parents[1]
    for path in (
        repo / "schemas/embedding_set_v1.schema.json",
        repo / "src/kbutillib/domains/ai/embeddings/embedding_set_v1.schema.json",
    ):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == _SCHEMA_SHA256
    found = []
    for path in sorted((_FIXTURES / "embedding_set_v1").rglob("*")):
        if path.is_file() and not path.is_symlink():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            found.append(f"{digest}  {path.relative_to(_FIXTURES)}")
    assert "\n".join(found) == _FIXTURE_SHA256
    assert (_FIXTURES / "embedding_set_v1/bad-symlink/second.npy").readlink() == Path("first.npy")


def _good_input():
    # Same synthetic manifest and arrays as KBDL's make_embedding_set_v1.py.
    manifest = json.loads((_FIXTURES / "embedding_set_v1/good/manifest.json").read_text())
    ids = ("row_1", " row_β ", "row_3")
    matrices = {
        "first": np.array([[1, 2], [np.nan, np.nan], [3, 4]], dtype="<f4"),
        "second": np.arange(9, dtype="<f4").reshape(3, 3),
    }
    return manifest, ids, matrices


def test_writer_reproduces_kbdl_bytes(tmp_path):
    destination = tmp_path / "written"
    written = EmbeddingSet.write(destination, *_good_input())
    good = _FIXTURES / "embedding_set_v1/good"
    assert {path.name for path in destination.iterdir()} == {path.name for path in good.iterdir()}
    for path in good.iterdir():
        assert (destination / path.name).read_bytes() == path.read_bytes()
    result = EmbeddingSet.open(good)
    assert written.ids == result.ids == ("row_1", " row_β ", "row_3")
    np.testing.assert_array_equal(result.get("first", "row_1"), [1, 2])
    assert not result.vectors("second").flags.writeable
    with pytest.raises(SkippedError, match="empty"):
        result.get("first", " row_β ")


@pytest.mark.parametrize("fixture", sorted((_FIXTURES / "embedding_set_v1").glob("bad-*")),
                         ids=lambda path: path.name)
def test_reader_refuses_kbdl_defects(fixture):
    with pytest.raises(ValueError):
        EmbeddingSet.open(fixture)


def test_hardlink_refused(tmp_path):
    manifest, ids, matrices = _good_input()
    path = tmp_path / "written"
    EmbeddingSet.write(path, manifest, ids, matrices)
    os.link(path / "first.npy", tmp_path / "alias.npy")
    with pytest.raises(ValueError, match="one link"):
        EmbeddingSet.open(path)


def test_writer_marks_serve_only_private(tmp_path):
    manifest, ids, matrices = _good_input()
    manifest["visibility"] = "public"
    manifest["models"]["first"]["distribution"] = "serve_only"
    destination = tmp_path / "written"
    assert EmbeddingSet.write(destination, manifest, ids, matrices).manifest["visibility"] == "private"
    with pytest.raises(FileExistsError):
        EmbeddingSet.write(destination, manifest, ids, matrices)


def test_failed_writer_leaves_no_output(tmp_path):
    manifest, ids, matrices = _good_input()
    matrices["first"][0, 0] = np.inf
    with pytest.raises(ValueError, match="non-finite"):
        EmbeddingSet.write(tmp_path / "written", manifest, ids, matrices)
    assert list(tmp_path.iterdir()) == []
