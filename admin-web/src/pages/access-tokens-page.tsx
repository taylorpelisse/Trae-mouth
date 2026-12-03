import { PageHeader } from "../components/ui/feedback";
import { AccessTokensSection } from "./access-tokens-section";

export function AccessTokensPage() {
  return (
    <>
      <PageHeader
        title="访问令牌"
        description="给脚本、CI 或外部面板调用管理接口；明文只在创建时显示一次"
      />
      <AccessTokensSection />
    </>
  );
}
