#!/usr/bin/env bash
set -euo pipefail
cd /out
test "$(uname -m)" = x86_64
test "$(getconf GNU_LIBC_VERSION)" = "glibc 2.17"
unset PYTHONPATH PYTHONHOME LD_LIBRARY_PATH
export PYTHONNOUSERSITE=1 PIP_CACHE_DIR=/out/pip-cache
curl -fL --retry 5 https://repo.anaconda.com/miniconda/Miniconda3-py310_24.7.1-0-Linux-x86_64.sh -o /tmp/installer.sh
echo '684cda724bc37e3bbbb342e440fc4cac515c92e91a489eb4359feca35382894b  /tmp/installer.sh' | sha256sum -c -
bash /tmp/installer.sh -b -p /opt/sft-conda
base=/opt/sft-conda
"$base/bin/conda" create --offline -y -p /opt/sft-env python=3.10 pip
"$base/bin/python" -m pip install conda-pack==0.8.1
export PATH=/opt/sft-env/bin:$base/bin:$PATH
python -m pip install --retries 6 --timeout 180 torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cu118
python -m pip install --prefer-binary 'torch==2.6.0+cu118' 'torchvision==0.21.0+cu118' numpy==1.26.4 pyarrow==16.1.0 datasets==4.0.0 transformers==4.57.3 peft==0.18.0 trl==0.24.0 ms-swift==4.6.2
python -m pip check
python -m pip freeze > requirements.lock
"$base/bin/conda-pack" -p /opt/sft-env -o swift-el7.tar.gz --force
mkdir /tmp/relocated
tar -xzf swift-el7.tar.gz -C /tmp/relocated
export PATH=/tmp/relocated/bin:/usr/bin:/bin
python /tmp/relocated/bin/conda-unpack
python check.py
swift sft --help >/dev/null
sha256sum swift-el7.tar.gz requirements.lock check.py install.sh > SHA256SUMS
echo 'CPU relocation check passed. Transfer only the files listed in SHA256SUMS and SHA256SUMS itself.'
