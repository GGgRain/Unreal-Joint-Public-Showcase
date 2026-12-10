//Copyright 2022~2024 DevGrain. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "Editor/Script/JointFileFormat.h"
#include "JointDslLibrary.h"

/**
 * Runs the compiler, Tools/joint_dsl.py, through the PythonScriptPlugin.
 * There is one compiler, so the editor, the commandlet and the offline tools agree.
 */
class FJointDslCompiler
{
public:

	/**
	 * Compile a .jdsl file to a joint-text document.
	 * The result has the document, the messages with their positions, the imported files (Dependencies) and where each node is defined (SourceMap).
	 * ErrorCode is Environment when the compiler can't run, None when the file has errors.
	 */
	static FJointFormatResult Compile(const FString& FilePath);

	/** Write a joint-text document as a generic .jdsl file (the same ids and text keys). */
	static FJointFormatResult Decompile(const FString& Document, const FString& FilePath);

	/** The new-file templates for a file or folder in the project (the plugins' vocabularies, then the project's JointScripts/_dsl/_new). */
	static bool ListTemplates(const FString& Origin, TArray<FJointDslTemplate>& OutTemplates, FString& OutError);

	/** Write a new .jdsl file from a template for the asset. Fails when the file exists or the template is unknown. */
	static bool WriteNewFile(const FString& Template, const FString& Asset, const FString& FilePath, FString& OutError);
};
