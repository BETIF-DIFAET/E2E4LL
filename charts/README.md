# Wavefier — Kubernetes Deployment

## Overview

This Helm chart deploys a gravitational-wave data replay and processing infrastructure on Kubernetes, providing an environment for the development and testing of low-latency analysis pipelines.

The infrastructure uses historical gravitational-wave frame (GWF) files to simulate real-time data acquisition from multiple interferometers. Replayed data are made available to processing applications, whose results can be stored in a shared VictoriaMetrics time-series database.

The deployment supports the three interferometers of the LIGO–Virgo network:

- Virgo (V1)
- LIGO Hanford (H1)
- LIGO Livingston (L1)

Each interferometer is managed by an independent Kubernetes Deployment, allowing different channels to be acquired and processed while maintaining a common replay configuration.

## Architecture

Each interferometer pipeline consists of two containers running within the same Kubernetes Pod:

- **IGWN Connect:** reads historical GWF files and replays their contents with timestamps shifted to the current GPS time.
- **Processor:** accesses the generated GWF files and performs the required data processing and publication operations.

The containers communicate through a shared `emptyDir` volume containing the generated GWF files.

All pipelines share a single VictoriaMetrics instance, which can be accessed by external analysis and visualization applications.

The processor currently included in the repository is a placeholder implementation intended to demonstrate and validate the infrastructure. It can be replaced with dedicated scientific processing applications.

```mermaid
flowchart TD
    NFS["Historical GWF collection<br/>Shared PVC or hostPath"]

    subgraph K8S["Kubernetes cluster"]
        subgraph V1["Virgo pipeline — V1"]
            VC["IGWN Connect"]
            VF["Shared frame storage"]
            VP["Processor"]
            VC --> VF --> VP
        end

        subgraph H1["Hanford pipeline — H1"]
            HC["IGWN Connect"]
            HF["Shared frame storage"]
            HP["Processor"]
            HC --> HF --> HP
        end

        subgraph L1["Livingston pipeline — L1"]
            LC["IGWN Connect"]
            LF["Shared frame storage"]
            LP["Processor"]
            LC --> LF --> LP
        end

        VM["VictoriaMetrics"]
        ING["Traefik Ingress"]

        VP --> VM
        HP --> VM
        LP --> VM

        VM <--> ING
    end

    NFS --> VC
    NFS --> HC
    NFS --> LC

    ING <--> EXT["External applications"]
```

## Repository structure

```text
charts/
├── Chart.yaml
├── Chart.lock
├── values.yaml
├── charts/
│   └── VictoriaMetrics chart dependency
├── templates/
│   ├── _helpers.tpl
│   ├── deployment.yaml
│   └── ingress.yaml
└── processor/
```

| Component | Description |
|---|---|
| `Chart.yaml` | Helm chart metadata and external dependencies. |
| `Chart.lock` | Locked Helm dependency versions. |
| `values.yaml` | Main infrastructure configuration. |
| `templates/deployment.yaml` | Generates one Deployment for each enabled interferometer. |
| `templates/_helpers.tpl` | Common labels, naming helpers and VictoriaMetrics endpoint configuration. |
| `templates/ingress.yaml` | Optional external HTTP access through Traefik. |
| `processor/` | Placeholder processing application. |

## Requirements

Before deploying the infrastructure, ensure that the following requirements are satisfied:

- A running Kubernetes cluster.
- Helm 3 and `kubectl` configured to access the cluster.
- Access to the required container registries.
- A collection of historical GWF files.
- Storage accessible from the Kubernetes worker nodes, either through an existing PersistentVolumeClaim or a local filesystem.
- Traefik Ingress controller, if external access is required.

## Installation

Clone the repository:

```bash
git clone https://github.com/BETIF-DIFAET/Wavefier.git
cd Wavefier
```

Download the Helm chart dependencies:

```bash
helm dependency build ./charts
```

The chart includes VictoriaMetrics Single as an optional dependency, with its version specified in `Chart.yaml` and `Chart.lock`.

Configure `charts/values.yaml` according to the available dataset, storage infrastructure and Kubernetes cluster configuration.

Alternatively, create a separate values file to retain deployment-specific configuration outside the default chart values:

```bash
cp charts/values.yaml my-values.yaml
```

Deploy the infrastructure:

```bash
helm upgrade --install e2e4ll ./charts \
    --namespace e2e4ll \
    --create-namespace \
    -f my-values.yaml
```

If the default `charts/values.yaml` has been configured directly, the additional `-f` argument can be omitted.

## Configuration

All infrastructure components can be configured through `values.yaml`.

### Input storage

Historical GWF files are mounted into the IGWN Connect containers using a common storage configuration.

The expected directory structure is:

```text
public-O4b/
├── V1/
│   ├── V-V1_...-GPS-DURATION.gwf
│   └── ...
├── H1/
│   ├── H-H1_...-GPS-DURATION.gwf
│   └── ...
└── L1/
    ├── L-L1_...-GPS-DURATION.gwf
    └── ...
```

The dataset directory is configured globally. The Helm template automatically appends the interferometer identifier to the configured `subPath`.

This allows the historical dataset to be changed without modifying each interferometer configuration individually.

#### PersistentVolumeClaim

To use an existing PVC:

```yaml
inputStorage:
  enabled: true
  type: pvc
  hostPath: ""
  existingClaim: e2e-replay-pvc
  mountPath: /input/frames
  readOnly: true
  subPath: virgo/data/public-O4b/
```

The resulting volume mounts are:

| Interferometer | PVC subdirectory | Container mount path |
|---|---|---|
| V1 | `virgo/data/public-O4b/V1` | `/input/frames` |
| H1 | `virgo/data/public-O4b/H1` | `/input/frames` |
| L1 | `virgo/data/public-O4b/L1` | `/input/frames` |

Each container therefore accesses only its corresponding interferometer directory while using the same IGWN Connect input argument:

```bash
--frames /input/frames
```

The PVC must already exist in the deployment namespace. The chart does not provision historical input storage.

If an NFS-backed PVC already exists in another namespace, a separate PV/PVC referencing the same NFS export can be created without duplicating the underlying dataset.

#### Local filesystem

Alternatively, historical data can be accessed through a `hostPath` volume:

```yaml
inputStorage:
  enabled: true
  type: hostPath
  hostPath: /storage/shared
  existingClaim: ""
  mountPath: /input/frames
  readOnly: true
  subPath: virgo/data/public-O4b/
```

The specified directory must exist on every eligible Kubernetes worker node, or the deployment must be restricted to nodes where the data are available.

For virtualized Kubernetes clusters, `hostPath` refers to the filesystem of the worker virtual machine, not directly to the hypervisor filesystem.

### Replay configuration

The replay interval is defined globally:

```yaml
replay:
  start: "1396416512"
  end: "1396486144"
```

Both parameters are expressed in GPS seconds and refer to the original observation timestamps of the historical dataset.

The same replay interval is passed to every enabled interferometer, providing a common reference for coincident replay.

The configured interval must overlap the available GWF files. For synchronized multi-interferometer replay, the Kubernetes worker clocks and replay timing configuration must also be consistent.

### Interferometer pipelines

The `pipelines` section defines the interferometers to be deployed and their respective channels.

For example:

```yaml
pipelines:
  l1:
    enabled: true
    interferometer: L1

    channels:
      - L1:GWOSC-4KHZ_R1_STRAIN
      - L1:GWOSC-4KHZ_R1_DQMASK
      - L1:GWOSC-4KHZ_R1_INJMASK

    rawChannels:
      - L1:GWOSC-4KHZ_R1_STRAIN
      - L1:GWOSC-4KHZ_R1_DQMASK

    fitChannels:
      - L1:GWOSC-4KHZ_R1_STRAIN
```

| Parameter | Description |
|---|---|
| `enabled` | Enables or disables the interferometer pipeline. |
| `interferometer` | Interferometer identifier, also used to determine the input storage subdirectory. |
| `channels` | Channels acquired and replayed by IGWN Connect. |
| `rawChannels` | Channels assigned to the current raw-data processing worker. |
| `fitChannels` | Channels assigned to the current analysis worker. |

The `rawChannels` and `fitChannels` parameters are associated with the placeholder processing implementation and may change as dedicated analysis applications are integrated.

Both lists must be subsets of `channels`. The Helm template validates this condition during manifest generation.

To disable an entire interferometer:

```yaml
pipelines:
  v1:
    enabled: false
```

The same configuration structure applies to Virgo, Hanford and Livingston.

Channel names must correspond to those contained in the historical GWF collection.

Additional interferometer pipelines can be defined using the same configuration structure.

### IGWN Connect

IGWN Connect is responsible for historical data acquisition and replay.

The common connector configuration is defined under `connector`:

```yaml
connector:
  image:
    repository: containers.ligo.org/ngdd/igwn-connect
    tag: latest
    pullPolicy: IfNotPresent

  args:
    - --source
    - replay
    - --sink
    - frames
    - --frames
    - /input/frames
    - --target-latency
    - "1"
    - --frame-duration
    - "1"
    - --output-dir
    - /data/frames
    - --max-files
    - "50"
    - --skip-all-gap
```

The Deployment template automatically adds the replay interval, interferometer-specific channels and optional monitoring arguments.

The main connector parameters are:

| Argument | Description |
|---|---|
| `--source replay` | Enables historical data replay. |
| `--sink frames` | Writes replayed data to GWF files. |
| `--frames` | Input frame directory inside the container. |
| `--target-latency` | Configures the replay latency. |
| `--frame-duration` | Duration of each generated GWF frame, in seconds. |
| `--output-dir` | Directory containing generated frames. |
| `--max-files` | Maximum number of retained output files. |
| `--skip-all-gap` | Skips frames containing only gaps. |
| `--replay-start` | Original dataset start GPS timestamp. |
| `--replay-end` | Original dataset end GPS timestamp. |
| `--channels` | Channels to be acquired and replayed. |

Keep `replicaCount` set to `1` to avoid duplicate ingestion of the same replay stream.

For reproducible deployments, use a verified image tag or immutable image digest instead of `latest`.

#### Monitoring

The IGWN Connect monitoring server can be enabled through:

```yaml
connector:
  monitorPort: 9090
  monitoring:
    enabled: true
```

When enabled, the Deployment template configures the monitoring arguments, container port, readiness probe and liveness probe.

The monitoring arguments should not also be included in `connector.args`, since the template generates them automatically.

The monitoring interface of each interferometer can be accessed independently using port forwarding:

```bash
kubectl port-forward -n e2e4ll \
    deployment/e2e4ll-l1 9090:9090
```

The monitoring interface is then accessible at:

```text
http://localhost:9090/
```

### Intermediate storage

Each interferometer Pod contains an independent `emptyDir` volume shared between IGWN Connect and its associated processing container.

```yaml
sharedStorage:
  sizeLimit: 10Gi

podSecurityContext:
  fsGroup: 1000
```

The volume is mounted at `/data`, with generated GWF files stored under `/data/frames`.

The storage is local to the Pod and is not shared between interferometers.

The number of retained GWF files is controlled by the IGWN Connect `--max-files` argument.

> [!NOTE]
> Intermediate storage is ephemeral. Generated frames and any associated processing state are lost when the corresponding Pod is replaced.

### Processing container

The processing container image is configured independently of IGWN Connect:

```yaml
processor:
  image:
    repository: YOUR_REGISTRY/processor
    tag: latest
    pullPolicy: Always
```

The current implementation is provided as a placeholder for infrastructure testing.

The processing container receives the interferometer configuration, channel lists and VictoriaMetrics ingestion endpoint through environment variables. Generated GWF files are accessible through the shared volume.

When integrating a different processing application, adapt the container image and, where necessary, the command and environment variables defined in `templates/deployment.yaml`.

## VictoriaMetrics

VictoriaMetrics is deployed as an optional Helm subchart and provides a common storage backend for all interferometer pipelines.

The default configuration deploys a single VictoriaMetrics instance using ephemeral storage.

```yaml
victoriametrics:
  enabled: true

  server:
    fullnameOverride: victoriametrics
    mode: deployment

    retentionPeriod: "30d"

    persistentVolume:
      enabled: false

    http:
      - name: http
        primary: true
        value: ":8429"
        tls: false

    service:
      type: ClusterIP
      servicePort: 8429

    ingress:
      enabled: false
```

Processing applications communicate directly with the internal Kubernetes Service:

```text
http://victoriametrics:8429/api/v1/import
```

The ingestion URL is automatically generated by the Helm chart based on the VictoriaMetrics Service name and port.

### Persistent storage

For long-running deployments, persistent storage can be enabled:

```yaml
victoriametrics:
  server:
    persistentVolume:
      enabled: true
      size: 50Gi
      storageClassName: YOUR_STORAGE_CLASS
      accessModes:
        - ReadWriteOnce
```

Ensure that the selected StorageClass exists and supports the requested access mode.

> [!WARNING]
> With persistence disabled, all database contents are lost when the VictoriaMetrics Pod is replaced.

### External VictoriaMetrics instance

The embedded VictoriaMetrics instance can be disabled when an existing database is available:

```yaml
victoriametrics:
  enabled: false

victoriaMetrics:
  importUrl: "http://external-victoriametrics:8428/api/v1/import"

ingress: false
```

An explicit `victoriaMetrics.importUrl` overrides the automatically generated ingestion endpoint.

Disable the parent chart Ingress when using an external database, unless its backend configuration has been adapted accordingly.

## External access

The chart provides an optional Traefik Ingress for accessing VictoriaMetrics from outside the Kubernetes cluster.

Enable it using:

```yaml
ingress: true
hostname: "victoriametrics.example.org"
```

The hostname must resolve to the external address of the Traefik Ingress controller.

VictoriaMetrics can then be accessed through:

```text
http://victoriametrics.example.org/
```

The Ingress forwards HTTP requests to the internal VictoriaMetrics Service.

The current Ingress template uses the `traefik` ingress class and contains release ownership annotations for the `e2e4ll` release and namespace. These annotations and the Ingress resource name should be adjusted if a different release or namespace is used.

> [!WARNING]
> The current Ingress configuration does not provide TLS or client authentication. It is intended for development and testing on trusted networks. Production deployments should configure encrypted connections and appropriate authentication and authorization mechanisms.

### Port forwarding

External access can also be tested without an Ingress:

```bash
kubectl port-forward -n e2e4ll \
    svc/victoriametrics 8429:8429
```

The database interface is available at:

```text
http://localhost:8429/vmui/
```

### HTTP API

VictoriaMetrics provides an HTTP API compatible with Prometheus and MetricsQL.

Set the database endpoint:

```bash
VM_URL="http://localhost:8429"
```

Check database availability:

```bash
curl "$VM_URL/health"
```

List available metrics:

```bash
curl "$VM_URL/api/v1/label/__name__/values"
```

The following endpoints are available for communication with the database:

| Endpoint | Description |
|---|---|
| `/health` | Database health check. |
| `/vmui/` | Web-based query interface. |
| `/api/v1/import` | JSON Lines data ingestion. |
| `/api/v1/import/prometheus` | Prometheus text-format ingestion. |
| `/api/v1/query` | Instant query. |
| `/api/v1/query_range` | Time-range query. |
| `/api/v1/export` | Export stored time-series samples. |
| `/api/v1/label/__name__/values` | List available metric names. |

The available metrics and their associated labels depend on the processing application deployed within the infrastructure.

Additional information about the available APIs can be found in the [VictoriaMetrics documentation](https://docs.victoriametrics.com/).

## References

- [Wavefier repository](https://github.com/BETIF-DIFAET/Wavefier)
- [BETIF-DIFAET Collaboration](https://github.com/BETIF-DIFAET)
- [IGWN Connect](https://pypi.org/project/igwn-connect/)
- [Gravitational Wave Open Science Center](https://gwosc.org/)
- [VictoriaMetrics](https://victoriametrics.com/)
- [VictoriaMetrics Helm charts](https://github.com/VictoriaMetrics/helm-charts)
- [Kubernetes documentation](https://kubernetes.io/docs/)
- [Helm documentation](https://helm.sh/docs/)
