# SHELL-MIND — Mini Project Synopsis (v1.3.4)

**Department of Computer Science & Engineering**  
**Mini Project Synopsis**  
**Shri Shankaracharya Technical Campus, Bhilai**  
**Semester:** 3rd (Session: 2026–27)

**Name of the Students (University Roll Number):**  
Md Imtiyaz (61) · Mo Moinuddin Ali (63) · Mohammad Ayaan (64) · Himanshu Verma (23)

**Project Title:**  
SHELL-MIND: Zero-Sum VRAM Orchestrated Multi-Agent Local AI System Architecture

**Name of the Guide:** R. Latha  
**Project Guide, Dept. of CSE (AI & ML)**

---

## Synopsis of Project

SHELL-MIND (release v1.3.4) is a privacy-first, fully offline local AI workstation that executes multi-agent software-engineering workflows on a single consumer GPU with 8 GB VRAM. The backend is a FastAPI (ASGI) HTTP/SSE server with append-only SQLite interaction auditing and lightweight RAG-Lite ingestion of PDF/TXT/CSV context. The core pipeline runs 4-bit NF4 quantized Qwen-series models sequentially under zero-sum VRAM orchestration: only the model required for the active stage occupies GPU memory; heavy specialists park the resident Router; the Critic coexists with the Router and independently verifies every draft. Models are loaded on demand and are never all resident in VRAM simultaneously. CPU/GPU copilot modes stream tokens live over Server-Sent Events (POST /chat/stream) via a single pump thread and a single-releaser generation lock, with abort-on-disconnect, prompt sanitization, and audit logging of every stream outcome. Release v1.3.4 closes the three High-severity defects from the independent review of v1.3.3: permanent generation-lock leakage when a worker thread cannot start, duplicate conversation threads in the browser after the first message, and authentication failure when the client overrides the server origin under key protection. The API is hardened with optional key authentication, sliding-window rate limits, path-aware body caps, opaque UUID upload tokens and strict path confinement, verified by 65 GPU-less contract tests in GitHub Actions CI plus on-hardware smoke tests. The frontend is a dependency-free HTML5/CSS3/ES6 stack with localStorage thread history, paired with a thin terminal CLI and optional Tailscale binding for private remote access without public-internet exposure.

---

## Hardware / Software Requirement

### Minimum hardware

- **CPU:** Multi-core x86_64 (Intel Core i7 / AMD Ryzen 7 class).
- **Memory:** 16 GB DDR4/DDR5 RAM.
- **GPU:** Dedicated NVIDIA GPU, strict 8 GB VRAM minimum (RTX 3060/4060/5050).
- **Storage:** ~60 GB SSD for enabled models' Hugging Face cache; NVMe preferred.
- **OS:** Linux (Ubuntu/Fedora) or Windows 11 with WSL2.

### Software stack

- **Backend:** Python 3.10+, FastAPI, Uvicorn (ASGI; HTTP/SSE), pypdf, Pillow.
- **AI engine:** PyTorch (CUDA 12+), Hugging Face Transformers, bitsandbytes (dynamic NF4 quantization).
- **Database:** SQLite3 for append-only interaction auditing.
- **Presentation:** Dependency-free custom web stack (HTML5, CSS3, ES6) + terminal CLI.

---

## Application of Project

- Local code copilot: free, privacy-focused, offline assistant for developers.
- VRAM-constrained agentic workflows on consumer GPUs without cloud GPUs.
- Document processing with bounded PDF/TXT/CSV context (RAG-Lite).
- Real-time streaming on POST /chat/stream for CPU Lite and GPU Copilot.

---

## Future Work (Scope of Work)

- Complete Medium and Low items from the independent review of v1.3.3 and merge to main.
- GGML/GGUF backends for larger coders under CPU/GPU split.
- Vector RAG (Chroma / FAISS) for larger document collections.
- Optional function-calling / web-search agents.

---

**Repository:** https://github.com/momoinuddin-ali/shell-mind  
**Release:** v1.3.4 · 65/65 contract tests · High findings H-01–H-03 closed  

**Institution:** Shri Shankaracharya Technical Campus, Bhilai  
**University:** Shri Shankaracharya Professional University (SSPU)
