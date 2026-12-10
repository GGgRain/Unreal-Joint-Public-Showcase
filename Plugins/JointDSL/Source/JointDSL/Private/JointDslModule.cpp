//Copyright 2022~2024 DevGrain. All Rights Reserved.

#include "GameplayTagsManager.h"
#include "JointDslLog.h"
#include "SJointDslNewFileDialog.h"
#include "Editor/FileLink/JointFileLinkActions.h"
#include "Styling/AppStyle.h"
#include "Interfaces/IPluginManager.h"
#include "Misc/Paths.h"
#include "Modules/ModuleManager.h"

#define LOCTEXT_NAMESPACE "JointDslModule"

DEFINE_LOG_CATEGORY(LogJointDsl);

/**
 * - Registers the gameplay tags of the plugin (Config/Tags/JointDSL.ini: the participants of the samples).
 *   The engine reads Config/Tags of game feature plugins only, so this plugin adds its folder itself.
 * - Registers "New Joint DSL File..." with Joint's file link actions (FJointFileLinkActions): Joint shows it in the File Links tab
 *   (group "JointDSL") and in the "Joint Files" section of the Content Browser folder menu.
 */
class FJointDslModule : public IModuleInterface
{
public:

	virtual void StartupModule() override
	{
		if (const TSharedPtr<IPlugin> Plugin = IPluginManager::Get().FindPlugin(TEXT("JointDSL")))
		{
			TagsDirectory = FPaths::ConvertRelativePathToFull(Plugin->GetBaseDir() / TEXT("Config") / TEXT("Tags"));
			UGameplayTagsManager::Get().AddTagIniSearchPath(TagsDirectory);
		}

		RegisterActions();
	}

	virtual void ShutdownModule() override
	{
		FJointFileLinkActions::UnregisterOwner(Owner);

		if (UObjectInitialized() && !TagsDirectory.IsEmpty()) RemoveTagIniSearchPath(UGameplayTagsManager::Get(), TagsDirectory, 0);
	}

private:

	/**
	 * UE 5.0 can't remove a tag search path (no RemoveTagIniSearchPath): there the path stays until the editor closes.
	 * The int argument prefers the first overload when it compiles.
	 */
	template <typename ManagerType>
	static auto RemoveTagIniSearchPath(ManagerType& Manager, const FString& Directory, int) -> decltype(Manager.RemoveTagIniSearchPath(Directory), void())
	{
		Manager.RemoveTagIniSearchPath(Directory);
	}

	template <typename ManagerType>
	static void RemoveTagIniSearchPath(ManagerType&, const FString&, long)
	{
	}

	void RegisterActions()
	{
		FJointFileLinkAction NewFile;
		NewFile.Name = TEXT("NewFile");
		NewFile.Owner = Owner;
		NewFile.Label = LOCTEXT("NewFile", "New Joint DSL File...");
		NewFile.ToolTip = LOCTEXT("NewFileTooltip", "Start a Joint manager from a .jdsl template: the file is written, applied, linked and saved.");
		NewFile.Icon = FSlateIcon(FAppStyle::GetAppStyleSetName(), "Icons.Plus");
		NewFile.Places = EJointFileLinkActionPlace::FileLinksTab | EJointFileLinkActionPlace::ContentBrowserFolder;
		NewFile.Execute = [](const FJointFileLinkActionContext& Context) { SJointDslNewFileDialog::Open(Context.PackagePath); };
		FJointFileLinkActions::Register(NewFile);
	}

private:

	FString TagsDirectory;

	/** The owner of the plugin's file link actions: their group in the File Links tab. */
	const FName Owner = TEXT("JointDSL");
};

IMPLEMENT_MODULE(FJointDslModule, JointDSL)

#undef LOCTEXT_NAMESPACE
