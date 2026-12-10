//Copyright 2022~2024 DevGrain. All Rights Reserved.

#include "JointDslLibrary.h"

#include "JointDslCompiler.h"
#include "JointDslFormat.h"
#include "JointDslLog.h"
#include "Interfaces/IPluginManager.h"
#include "UObject/Package.h"
#include "JointManager.h"
#include "Editor/Graph/JointEdGraph.h"
#include "Editor/Script/JointScriptingLibrary.h"
#include "HAL/FileManager.h"
#include "Misc/PackageName.h"
#include "Misc/Paths.h"

namespace JointDslLibraryHelpers
{
	const TCHAR* const SourceExtension = TEXT(".jdsl");
}

FJointScriptResult UJointDslLibrary::CompileFile(const FString& FilePath, FString& OutText)
{
	OutText.Reset();

	if (!IsDslFile(FilePath))
	{
		return FJointScriptResult::Failure(EJointScriptErrorCode::InvalidInput, FString::Printf(TEXT("[%s] is not a .jdsl file."), *FilePath));
	}

	const FString Source = NormalizePath(FilePath);

	if (!IFileManager::Get().FileExists(*Source))
	{
		return FJointScriptResult::Failure(EJointScriptErrorCode::Environment, FString::Printf(TEXT("[%s] doesn't exist."), *Source));
	}

	FJointFormatResult Compiled = FJointDslCompiler::Compile(Source);

	FJointScriptResult Result = Compiled.bSucceeded
		? FJointScriptResult::Success(FString::Printf(TEXT("Compiled [%s]."), *Source))
		: FJointScriptResult::Failure(Compiled.ErrorCode == EJointScriptErrorCode::None ? EJointScriptErrorCode::InvalidInput : Compiled.ErrorCode,
			FString::Printf(TEXT("[%s] has errors."), *Source));

	Result.File = Source;
	Result.Messages = MoveTemp(Compiled.Messages);
	Result.Dependencies = MoveTemp(Compiled.Dependencies);
	OutText = MoveTemp(Compiled.Document);
	return Result;
}

TArray<FJointDslTemplate> UJointDslLibrary::GetNewFileTemplates()
{
	TArray<FJointDslTemplate> Templates;
	FString Error;
	if (!FJointDslCompiler::ListTemplates(UJointScriptingLibrary::GetScriptsDirectory(), Templates, Error))
	{
		UE_LOG(LogJointDsl, Warning, TEXT("The new-file templates could not be listed: %s"), *Error);
	}
	return Templates;
}

FString UJointDslLibrary::GetDefaultFile(const FString& Asset)
{
	const FString PackageName = FPackageName::ObjectPathToPackageName(Asset);
	const FString ProjectDirectory = NormalizePath(FPaths::ProjectDir()) / TEXT("");

	//An asset of a plugin inside the project: next to the plugin's other scripts.
	FString Mount = PackageName.RightChop(1);
	FString Path;
	if (Mount.Split(TEXT("/"), &Mount, &Path))
	{
		const TSharedPtr<IPlugin> Plugin = IPluginManager::Get().FindPlugin(Mount);
		if (Plugin.IsValid() && Plugin->CanContainContent())
		{
			const FString PluginDirectory = NormalizePath(Plugin->GetBaseDir());
			if (PluginDirectory.StartsWith(ProjectDirectory)) return PluginDirectory / TEXT("JointScripts") / Path + JointDslLibraryHelpers::SourceExtension;
		}
	}

	return NormalizePath(UJointScriptingLibrary::GetScriptsDirectory() / PackageName.RightChop(1) + JointDslLibraryHelpers::SourceExtension);
}

FJointScriptResult UJointDslLibrary::CreateFile(const FString& Asset, const FString& Template, const FString& File)
{
	const FString PackageName = FPackageName::ObjectPathToPackageName(Asset);
	const FString FinalFile = File.IsEmpty() ? GetDefaultFile(PackageName) : NormalizePath(File);

	const auto Fail = [&FinalFile](const EJointScriptErrorCode ErrorCode, const FString& Message)
	{
		FJointScriptResult Result = FJointScriptResult::Failure(ErrorCode, Message);
		Result.File = FinalFile;
		return Result;
	};

	FText Reason;
	if (!FPackageName::IsValidLongPackageName(PackageName, false, &Reason))
	{
		return Fail(EJointScriptErrorCode::InvalidInput, FString::Printf(TEXT("[%s] is not a valid package path: %s"), *Asset, *Reason.ToString()));
	}

	if (FindPackage(nullptr, *PackageName) || FPackageName::DoesPackageExist(PackageName))
	{
		return Fail(EJointScriptErrorCode::InvalidInput, FString::Printf(TEXT("[%s] exists. A new file starts a new Joint manager: link an existing one to a file instead."), *PackageName));
	}

	if (!IsDslFile(FinalFile) || IsVocabularyFile(FinalFile))
	{
		return Fail(EJointScriptErrorCode::InvalidInput, FString::Printf(TEXT("[%s] must be a .jdsl file outside the _dsl folders."), *FinalFile));
	}

	FString Error;
	if (!FJointDslCompiler::WriteNewFile(Template, PackageName, FinalFile, Error))
	{
		return Fail(EJointScriptErrorCode::InvalidInput, FString::Printf(TEXT("[%s] was not written: %s"), *FinalFile, *Error));
	}

	//From here on, a failure removes what was made.
	const auto Undo = [&FinalFile](UJointManager* Created, FJointScriptResult Result)
	{
		if (Created)
		{
			UPackage* Package = Created->GetPackage();
			Created->ClearFlags(RF_Public | RF_Standalone);
			Created->MarkAsGarbage();
			Package->SetDirtyFlag(false);
			Package->MarkAsGarbage();
		}

		IFileManager::Get().Delete(*FinalFile, false, true, true);
		Result.Manager = nullptr;
		Result.Message += TEXT(" The new file was deleted again.");
		return Result;
	};

	FJointApplyOptions ApplyOptions;
	ApplyOptions.bCreateMissing = true;
	ApplyOptions.bWriteBack = false;
	ApplyOptions.Format = UJointDslFormat::StaticClass();

	const FJointScriptResult Applied = UJointScriptingLibrary::Apply(nullptr, FinalFile, ApplyOptions);
	if (!Applied.bSucceeded || !Applied.Manager) return Undo(Applied.bCreated ? Applied.Manager.Get() : nullptr, Applied);

	FJointLinkOptions LinkOptions;
	LinkOptions.Format = UJointDslFormat::StaticClass();

	FJointScriptResult Result = UJointScriptingLibrary::Link(Applied.Manager, FinalFile, LinkOptions);
	if (Result.bSucceeded) Result = UJointScriptingLibrary::Save(Applied.Manager);
	if (!Result.bSucceeded) return Undo(Applied.Manager, Result);

	Result.Message = FString::Printf(TEXT("Created [%s] from the template [%s], linked to [%s]."), *PackageName, *Template, *FinalFile);
	Result.Manager = Applied.Manager;
	Result.File = FinalFile;
	Result.bCreated = true;
	Result.Dependencies = Applied.Dependencies;
	Result.Messages.Insert(Applied.Messages, 0);
	return Result;
}

bool UJointDslLibrary::IsDslFile(const FString& FilePath)
{
	return FilePath.EndsWith(JointDslLibraryHelpers::SourceExtension, ESearchCase::IgnoreCase);
}

bool UJointDslLibrary::IsVocabularyFile(const FString& FilePath)
{
	return IsDslFile(FilePath) && NormalizePath(FilePath).Contains(TEXT("/_dsl/"));
}

FString UJointDslLibrary::NormalizePath(const FString& FilePath)
{
	FString Path = FPaths::ConvertRelativePathToFull(FilePath);
	FPaths::NormalizeFilename(Path);
	FPaths::CollapseRelativeDirectories(Path);
	return Path;
}
