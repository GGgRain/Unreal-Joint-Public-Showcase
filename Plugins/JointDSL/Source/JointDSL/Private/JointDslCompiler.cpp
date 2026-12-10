//Copyright 2022~2024 DevGrain. All Rights Reserved.

#include "JointDslCompiler.h"

#include "IPythonScriptPlugin.h"
#include "Dom/JsonObject.h"
#include "Editor/Script/JointScriptingLibrary.h"
#include "HAL/FileManager.h"
#include "Interfaces/IPluginManager.h"
#include "Misc/FileHelper.h"
#include "Misc/Guid.h"
#include "Misc/Paths.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"

namespace JointDslCompilerHelpers
{
	FString GetToolsDirectory()
	{
		const TSharedPtr<IPlugin> Plugin = IPluginManager::Get().FindPlugin(TEXT("JointDSL"));
		return Plugin.IsValid() ? FPaths::ConvertRelativePathToFull(Plugin->GetBaseDir() / TEXT("Tools")) : FString();
	}

	FString Normalize(const FString& Path)
	{
		FString Normalized = FPaths::ConvertRelativePathToFull(Path);
		FPaths::NormalizeFilename(Normalized);
		FPaths::CollapseRelativeDirectories(Normalized);
		return Normalized;
	}

	/**
	 * A path as a Python string literal. Forward slashes, so only quotes need an escape.
	 */
	FString ToPythonPath(const FString& Path)
	{
		return TEXT("'") + Normalize(Path).Replace(TEXT("'"), TEXT("\\'")) + TEXT("'");
	}

	EJointScriptMessageSeverity ToSeverity(const FString& Severity)
	{
		if (Severity == TEXT("error")) return EJointScriptMessageSeverity::Error;
		if (Severity == TEXT("warning")) return EJointScriptMessageSeverity::Warning;
		return EJointScriptMessageSeverity::Info;
	}

	FJointFormatResult Failure(const EJointScriptErrorCode ErrorCode, const FString& Message)
	{
		FJointFormatResult Result;
		Result.ErrorCode = ErrorCode;
		Result.Messages.Emplace(EJointScriptMessageSeverity::Error, Message);
		return Result;
	}

	/**
	 * Initialize Python if it is enabled but not initialized yet (a commandlet). UE 5.0 has no
	 * IsPythonInitialized/ForceEnablePythonAtRuntime: it initializes Python when it is available, and the
	 * overload for an engine without them does nothing (the int argument prefers the first one when it compiles).
	 */
	template <typename PluginType>
	auto EnsurePythonInitialized(PluginType* Python, int) -> decltype(Python->ForceEnablePythonAtRuntime(), void())
	{
		if (!Python->IsPythonInitialized()) Python->ForceEnablePythonAtRuntime();
	}

	template <typename PluginType>
	void EnsurePythonInitialized(PluginType*, long)
	{
	}

	/**
	 * Run a call of joint_dsl with the compiler reloaded, so an edited compiler or prelude takes effect without restarting the editor.
	 */
	bool Run(const FString& Call, FString& OutError)
	{
		IPythonScriptPlugin* Python = IPythonScriptPlugin::Get();

		if (!Python || !Python->IsPythonAvailable())
		{
			OutError = TEXT("Joint DSL files (.jdsl) need the Python Editor Script Plugin.");
			return false;
		}

		EnsurePythonInitialized(Python, 0);

		const FString ToolsDirectory = GetToolsDirectory();

		if (ToolsDirectory.IsEmpty() || !IFileManager::Get().FileExists(*(ToolsDirectory / TEXT("joint_dsl.py"))))
		{
			OutError = FString::Printf(TEXT("The DSL compiler is missing: [%s]."), *(ToolsDirectory / TEXT("joint_dsl.py")));
			return false;
		}

		FPythonCommandEx Command;
		Command.ExecutionMode = EPythonCommandExecutionMode::ExecuteFile;
		Command.FileExecutionScope = EPythonFileExecutionScope::Private;
		Command.Flags = EPythonCommandFlags::Unattended;
		Command.Command = FString::Printf(TEXT(
			"import importlib, sys\n"
			"_tools = %s\n"
			"if _tools not in sys.path: sys.path.insert(0, _tools)\n"
			"import joint_text, joint_dsl\n"
			"importlib.reload(joint_text)\n"
			"importlib.reload(joint_dsl)\n"
			"%s\n"),
			*ToPythonPath(ToolsDirectory), *Call);

		if (!Python->ExecPythonCommandEx(Command))
		{
			OutError = FString::Printf(TEXT("The DSL compiler failed to run: %s"), *Command.CommandResult);
			return false;
		}

		return true;
	}

	/** The catalog the compiler checks against. Written when it is missing. */
	bool GetCatalog(FString& OutCatalog, FString& OutError)
	{
		OutCatalog = UJointScriptingLibrary::GetScriptsDirectory() / TEXT("_schema/joint-catalog.json");
		if (IFileManager::Get().FileExists(*OutCatalog)) return true;

		const FJointScriptResult CatalogResult = UJointScriptingLibrary::WriteCatalog(FString());
		if (CatalogResult.bSucceeded) return true;

		OutError = CatalogResult.Message;
		return false;
	}

	FString MakeWorkFile(const TCHAR* Extension)
	{
		const FString WorkDirectory = FPaths::ConvertRelativePathToFull(FPaths::ProjectSavedDir() / TEXT("JointDsl"));
		IFileManager::Get().MakeDirectory(*WorkDirectory, true);
		return WorkDirectory / FGuid::NewGuid().ToString(EGuidFormats::Digits) + Extension;
	}
}

FJointFormatResult FJointDslCompiler::Compile(const FString& FilePath)
{
	using namespace JointDslCompilerHelpers;

	FString Error;
	FString Catalog;
	if (!GetCatalog(Catalog, Error)) return Failure(EJointScriptErrorCode::Environment, Error);

	const FString DocumentFile = MakeWorkFile(TEXT(".joint.json"));
	const FString MessagesFile = MakeWorkFile(TEXT(".messages.json"));

	ON_SCOPE_EXIT
	{
		IFileManager::Get().Delete(*DocumentFile, false, true, true);
		IFileManager::Get().Delete(*MessagesFile, false, true, true);
	};

	const FString Call = FString::Printf(TEXT("joint_dsl.compile_to_files(%s, %s, %s, %s)"),
		*ToPythonPath(FilePath), *ToPythonPath(DocumentFile), *ToPythonPath(MessagesFile), *ToPythonPath(Catalog));

	FString MessagesText;
	if (!Run(Call, Error)) return Failure(EJointScriptErrorCode::Environment, Error);
	if (!FFileHelper::LoadFileToString(MessagesText, *MessagesFile)) return Failure(EJointScriptErrorCode::Environment, TEXT("The DSL compiler wrote no result."));

	FJointFormatResult Result;
	TSharedPtr<FJsonObject> Output;

	if (FJsonSerializer::Deserialize(TJsonReaderFactory<>::Create(MessagesText), Output) && Output.IsValid())
	{
		const TArray<TSharedPtr<FJsonValue>>* Items;
		if (Output->TryGetArrayField(TEXT("messages"), Items))
		{
			for (const TSharedPtr<FJsonValue>& Item : *Items)
			{
				const TSharedPtr<FJsonObject> Object = Item->AsObject();
				if (!Object.IsValid()) continue;

				FJointScriptMessage& Message = Result.Messages.Emplace_GetRef(ToSeverity(Object->GetStringField(TEXT("severity"))), Object->GetStringField(TEXT("message")));
				const FString File = Object->GetStringField(TEXT("file"));

				if (!File.IsEmpty())
				{
					Message.File = Normalize(File);
					Message.Line = static_cast<int32>(Object->GetNumberField(TEXT("line")));
					Message.Column = static_cast<int32>(Object->GetNumberField(TEXT("col")));
				}
			}
		}

		const TArray<TSharedPtr<FJsonValue>>* Dependencies;
		if (Output->TryGetArrayField(TEXT("dependencies"), Dependencies))
		{
			for (const TSharedPtr<FJsonValue>& Dependency : *Dependencies) Result.Dependencies.Add(Normalize(Dependency->AsString()));
		}

		const TSharedPtr<FJsonObject>* SourceMap;
		if (Output->TryGetObjectField(TEXT("sourceMap"), SourceMap))
		{
			for (const TPair<FString, TSharedPtr<FJsonValue>>& Pair : (*SourceMap)->Values)
			{
				const TSharedPtr<FJsonObject> Object = Pair.Value->AsObject();
				if (!Object.IsValid()) continue;

				FJointSourceLocation& Location = Result.SourceMap.Add(Pair.Key);
				Location.File = Normalize(Object->GetStringField(TEXT("file")));
				Location.Line = static_cast<int32>(Object->GetNumberField(TEXT("line")));
				Location.Column = static_cast<int32>(Object->GetNumberField(TEXT("col")));
			}
		}
	}

	Result.bSucceeded = FFileHelper::LoadFileToString(Result.Document, *DocumentFile);
	if (!Result.bSucceeded) Result.Document.Reset();

	return Result;
}

bool FJointDslCompiler::ListTemplates(const FString& Origin, TArray<FJointDslTemplate>& OutTemplates, FString& OutError)
{
	using namespace JointDslCompilerHelpers;

	OutTemplates.Reset();

	const FString ResultFile = MakeWorkFile(TEXT(".templates.json"));
	ON_SCOPE_EXIT { IFileManager::Get().Delete(*ResultFile, false, true, true); };

	FString Text;
	if (!Run(FString::Printf(TEXT("joint_dsl.templates_to_file(%s, %s)"), *ToPythonPath(Origin), *ToPythonPath(ResultFile)), OutError)) return false;
	if (!FFileHelper::LoadFileToString(Text, *ResultFile))
	{
		OutError = TEXT("The DSL compiler wrote no result.");
		return false;
	}

	TArray<TSharedPtr<FJsonValue>> Items;
	if (!FJsonSerializer::Deserialize(TJsonReaderFactory<>::Create(Text), Items))
	{
		OutError = TEXT("The DSL compiler wrote an invalid result.");
		return false;
	}

	for (const TSharedPtr<FJsonValue>& Item : Items)
	{
		const TSharedPtr<FJsonObject> Object = Item->AsObject();
		if (!Object.IsValid()) continue;

		FJointDslTemplate& Template = OutTemplates.AddDefaulted_GetRef();
		Template.Name = Object->GetStringField(TEXT("name"));
		Template.File = Normalize(Object->GetStringField(TEXT("file")));
		Template.Description = Object->GetStringField(TEXT("description"));
	}

	return true;
}

bool FJointDslCompiler::WriteNewFile(const FString& Template, const FString& Asset, const FString& FilePath, FString& OutError)
{
	using namespace JointDslCompilerHelpers;

	const FString ResultFile = MakeWorkFile(TEXT(".new.json"));
	ON_SCOPE_EXIT { IFileManager::Get().Delete(*ResultFile, false, true, true); };

	//The template name and the asset are Python string literals too: quotes and backslashes are escaped.
	const auto Literal = [](const FString& Value) { return TEXT("'") + Value.Replace(TEXT("\\"), TEXT("\\\\")).Replace(TEXT("'"), TEXT("\\'")) + TEXT("'"); };

	FString Text;
	if (!Run(FString::Printf(TEXT("joint_dsl.new_file_to_file(%s, %s, %s, %s)"), *Literal(Template), *Literal(Asset), *ToPythonPath(FilePath), *ToPythonPath(ResultFile)), OutError)) return false;

	TSharedPtr<FJsonObject> Result;
	if (!FFileHelper::LoadFileToString(Text, *ResultFile) || !FJsonSerializer::Deserialize(TJsonReaderFactory<>::Create(Text), Result) || !Result.IsValid())
	{
		OutError = TEXT("The DSL compiler wrote no result.");
		return false;
	}

	OutError = Result->GetStringField(TEXT("error"));
	return OutError.IsEmpty();
}

FJointFormatResult FJointDslCompiler::Decompile(const FString& Document, const FString& FilePath)
{
	using namespace JointDslCompilerHelpers;

	FString Error;
	FString Catalog;
	if (!GetCatalog(Catalog, Error)) return Failure(EJointScriptErrorCode::Environment, Error);

	const FString DocumentFile = MakeWorkFile(TEXT(".joint.json"));
	const FString ErrorFile = MakeWorkFile(TEXT(".error.txt"));

	ON_SCOPE_EXIT
	{
		IFileManager::Get().Delete(*DocumentFile, false, true, true);
		IFileManager::Get().Delete(*ErrorFile, false, true, true);
	};

	if (!FFileHelper::SaveStringToFile(Document, *DocumentFile, FFileHelper::EEncodingOptions::ForceUTF8WithoutBOM))
	{
		return Failure(EJointScriptErrorCode::Environment, FString::Printf(TEXT("Failed to write [%s]."), *DocumentFile));
	}

	IFileManager::Get().MakeDirectory(*FPaths::GetPath(FilePath), true);

	const FString Call = FString::Printf(TEXT(
		"_error = joint_dsl.decompile_to_file(%s, %s, %s)\n"
		"open(%s, 'w', encoding='utf-8').write(_error or '')"),
		*ToPythonPath(DocumentFile), *ToPythonPath(FilePath), *ToPythonPath(Catalog), *ToPythonPath(ErrorFile));

	FString DecompileError;
	if (!Run(Call, Error)) return Failure(EJointScriptErrorCode::Environment, Error);
	if (!FFileHelper::LoadFileToString(DecompileError, *ErrorFile)) return Failure(EJointScriptErrorCode::Environment, TEXT("The DSL compiler wrote no result."));

	if (!DecompileError.IsEmpty())
	{
		return Failure(EJointScriptErrorCode::InvalidInput, FString::Printf(TEXT("The document can't be written in the DSL: %s"), *DecompileError));
	}

	FJointFormatResult Result;
	Result.bSucceeded = true;
	return Result;
}
