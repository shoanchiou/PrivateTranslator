# PrivateTranslator 雲端 GPU 工具與部署範本

依 Astra Max 審查與官方條款核對後，兩個雲端額度明確分工如下：

| 範本 | 適用額度 | 定位與合規說明 |
| --- | --- | --- |
| [modal_server.py](modal_server.py) | Modal **\$30／月** | **外部 OpenAI-compatible HTTPS API**。按秒計費、閒置 5 分鐘自動歸零（\$0），`max_containers=1`，支援 Modal Proxy Auth；適合接進 PrivateTranslator 的「雲端／模型」進行精翻（M2/M3）或低頻遠端呼叫。 |
| [colab_batch_translate.ipynb](colab_batch_translate.ipynb) | Google Colab **300 Units** | **互動式 Google Drive 批次精翻與模型評測**。不啟用 Web Server、不使用 Quick Tunnel、不暴露 API Key，完全符合 Colab 服務條款；T4 約 165–185 小時、L4 約 62–100 小時。 |

## 一、Modal 部署步驟（`modal_server.py`）
```bash
pip install modal
modal setup
modal secret create privatetranslator-auth API_KEY=<自行產生一組強密鑰>
modal deploy cloud/modal_server.py
```
- 已明確清除 `llama.cpp` CUDA 映像預設 `ENTRYPOINT`（`.entrypoint([])`），避免啟動 Modal Python runtime 失敗。
- 可透過環境變數固定版本：`PT_LLAMA_IMAGE`（image tag/digest）、`PT_MODEL_REVISION`（HuggingFace commit SHA）、`PT_MODAL_PROXY_AUTH=1`（在喚醒 GPU 前先以 Modal Proxy Token 驗證）。
- **請求逾時限制**：Modal Web Function 單筆 HTTP 請求上限為 **150 秒**；PrivateTranslator M2/M3 採逐行串流請求，因此不受長檔案影響。
- **費用估算**：以官方 L4 約 US\$0.000206／秒計算，\$30 理論上限約 **40.5 GPU 小時／月**（未扣除容器啟動與閒置尾段）。
- 部署完成後，於 PrivateTranslator 右上角「**雲端／模型**」填入 `https://<workspace>--privatetranslator-llm-serve.modal.run/v1` 與對應 `API_KEY`。

## 二、Google Colab 互動式批次翻譯（`colab_batch_translate.ipynb`）
1. 將 `cloud/colab_batch_translate.ipynb` 上傳至 Google Colab，執行階段選 **L4**（推薦）或 **T4**。
2. 依序執行 Cell 1–4：會自動將模型快取在 Google Drive `MyDrive/PrivateTranslator_Colab/models/`，並翻譯 `input/` 內的 `.txt`／`.srt` 至 `output/`。
3. 若需要使用術語表，可將 `glossary.json` 放進 `MyDrive/PrivateTranslator_Colab/glossary.json`。
4. 執行完畢請手動中斷並刪除 Colab 執行階段以節省 Units。

## 三、本機安全與隱私設計
- `secrets.local.json` 採 v2 結構，將 API Key 嚴格綁定至 `(profile_id, kind, normalized_base_url)`；變更端點網址後禁止沿用舊金鑰。
- 遠端端點預設僅允許 **HTTPS 公開位址**（DNS 解析結果也會驗證），並停用 HTTP 重新導向與環境代理；認證／設定錯誤（400/401/403/404）不會自動回退本機。
- 切換至遠端引擎或更換遠端端點時，網頁控制台會自動隔離並清空翻譯上文，避免本機私人內容被意外送上雲端。
