# OCI 基线与中间件测试脚本

两个脚本。`ax-baseline.py` 测两台机器的 CPU、内存、网络和磁盘。`ax-cluster.py` 测三节点加一台客户端上的 MySQL、PostgreSQL、MongoDB、Kafka。

脚本不带账号信息。compartment、区域、SSH 来源由命令行传入。登录密钥每轮临时生成在结果目录，不读取本机已有密钥。

## 前提

控制机已配置 OCI CLI，能调用目标 compartment。`oci` 不在默认 PATH 时，把 `~/bin` 加进去。需要 `ssh` 和 `ssh-keygen`。

## 基线

检查计划，不建机：

    PATH=$HOME/bin:$PATH python3 ax-baseline.py --dry-run \
        --compartment ocid1.compartment.oc1..example \
        --region us-ashburn-1

正式跑。默认 4 OCPU、32 GB、200 GB 数据盘、120 VPU、每项 10 次。机型是 E5、E6、E6.Ax，每种 9 对。

    PATH=$HOME/bin:$PATH python3 ax-baseline.py \
        --compartment ocid1.compartment.oc1..example \
        --region us-ashburn-1

改规格：

    PATH=$HOME/bin:$PATH python3 ax-baseline.py \
        --compartment ocid1.compartment.oc1..example \
        --region us-phoenix-1 \
        --ocpus 8 --memory 64 --repeats 5

结果在 `ax-baseline-results/<轮次>/`。回收：

    PATH=$HOME/bin:$PATH python3 ax-baseline.py \
        --cleanup-only ax-baseline-results/<轮次>/state.json

## 中间件

一次一个应用。测完删除，再跑下一个。不要四个同时跑，客户端会和数据节点抢同一档容量。

    PATH=$HOME/bin:$PATH python3 ax-cluster.py e6 \
        --app mysql --place cross-fd \
        --compartment ocid1.compartment.oc1..example \
        --region us-ashburn-1

机型参数是 `e5`、`e6`、`ax`。`--place` 是 `same-fd`、`cross-fd`、`cross-ad`。这里的 `cross-fd` 是三台数据节点各占一个故障域，加一台客户端。基线脚本里的 `cross-fd` 是一对两台，两个词不是同一件事。

Kafka 在 Ashburn 没有容量时换区域：

    PATH=$HOME/bin:$PATH python3 ax-cluster.py e6 \
        --app kafka --place cross-fd \
        --compartment ocid1.compartment.oc1..example \
        --region us-phoenix-1

结果在 `ax-cluster-results/<轮次>/`。回收命令与基线相同，把路径换成该目录的 `state.json`。

## 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| --compartment | 无，必填 | compartment 或 tenancy 的 OCID |
| --region | us-ashburn-1 | 不使用脚本内的子网 |
| --subnet | 无 | 已有子网的 OCID。不给则新建 VCN |
| --ssh-cidr | 0.0.0.0/0 | 放行 22 端口的来源 |
| --ocpus | 4 | 1 到 94 |
| --memory | 32 | GB，不超过 ocpus 的 64 倍 |
| --volume | 200 | GB，仅基线的数据盘 |
| --vpus | 120 | 仅基线 |
| --repeats | 10 | 仅基线 |

缺 `--compartment` 时 `--dry-run` 返回退出码 2，不建机。
